import asyncio
import errno
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import helpers

from lmp import fileops, sidecar
from lmp.db import SCHEMA, Database
from lmp.favorites import Favorites
from lmp.fileops import FileOps, template_parts
from lmp.hashing import Hasher
from lmp.library import Library
from lmp.repair import _load_unknown, _remember_unknown
from lmp.tasks import TaskManager
from lmp.thumbs import Thumbs
from lmp.util import LmpError, LockTable, Places, entry_id, path_key

WINDOWS = os.name == "nt"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(40)
MP4 = b"\0\0\0\x20ftypisom" + bytes(40)


class FakeLibrary:
    """The members of Library that FileOps uses."""

    def __init__(self, env):
        self.env = env
        self.locks, self.places = LockTable(), Places()
        self.known = {}
        self.added_folders = []
        self.link_targets = ()
        self.moves, self.new_ids = {}, {}

    def links(self, category, root_index):
        return self.link_targets

    def add_folder(self, category, root_index, folder):
        self.added_folders.append((category, root_index, folder))

    async def register_file(self, category, path):
        self.known[entry_id(path)] = entry = self.read(category, path)
        return entry

    async def forget(self, id):
        self.known.pop(id, None)

    async def begin_moves(self, moves):
        self.moves.update((entry.path, target) for target, entry in moves.items())

    async def end_moves(self, old_paths):
        for path in old_paths:
            del self.moves[path]

    def moved(self, old_id, new_id):
        self.new_ids[old_id] = new_id

    def find(self, id):
        id = self.new_ids.get(id, id)
        if id not in self.known:
            raise LmpError("not_found", status=404)
        return self.known[id]

    def by_filename(self, name):
        return [entry for entry in self.known.values() if entry.file_name == name]

    async def refresh(self, entry):
        return await self.register_file(entry.category, entry.path)

    def entries(self, category):
        return [entry for entry in self.known.values() if entry.category == category]

    def to_card(self, entry):
        return {"id": entry.id, "name": entry.stem}

    def read(self, category, path):
        root = next(r for r in self.env.roots(category) if path.startswith(r + os.sep))
        info = os.stat(path)
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        return SimpleNamespace(
            id=entry_id(path), category=category, root_index=self.env.roots(category).index(root), root=root, path=path,
            rel=rel, folder=rel.rpartition("/")[0],
            file_name=os.path.basename(path), stem=os.path.splitext(os.path.basename(path))[0],
            size=info.st_size, mtime_ns=info.st_mtime_ns,
            offline=False, meta=dict.fromkeys(sidecar.META_KEYS), preview=sidecar.find_preview(path))


class MemoryDb:
    """Database without files and threads: opening the real one is the slowest part of a small test."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.conn.executescript(SCHEMA)

    async def run(self, fn, *args):
        return fn(self.conn, *args)


class FakeFavorites:
    def __init__(self):
        self.calls = []

    def moved(self, old, new):
        self.calls.append(("moved", old.rel, new.rel))

    def forget_file(self, entry):
        self.calls.append(("forget", entry.rel))

    def is_favorite(self, entry):
        return False


class FakeThumbs:
    async def make(self, src, dst):
        with open(src, "rb") as source, open(dst, "wb") as target:
            target.write(b"small " + source.read(4))
        return True


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # its stack traces take 3/4 of the time
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env = helpers.FakeEnv(folder.name)
        self.root = self.env.roots("loras")[0]
        self.db = MemoryDb()
        self.addCleanup(self.db.conn.close)
        self.hasher = Hasher(self.db, self.env)
        self.library = FakeLibrary(self.env)
        self.favorites = FakeFavorites()
        self.settings = {"path_template": "{base_model}/{author}"}
        self.tasks = TaskManager()
        self.ops = FileOps(self.env, self.library, self.hasher, self.favorites, self.tasks, self.settings, FakeThumbs())
        self.binned = []
        self.refuse = ()  # names that the recycle bin does not take
        if self.id().rpartition(".")[2] != "test_files_in_use_for_a_moment":
            waits = mock.patch.object(fileops, "_WAITS", ())
            waits.start()
            self.addCleanup(waits.stop)
        for target in ("lmp.fileops.recycle", "lmp.fileops.can_recycle"):
            patched = mock.patch(target, self.recycle if target.endswith(".recycle") else lambda *_: True)
            patched.start()
            self.addCleanup(patched.stop)

    def recycle(self, paths):
        """Like the real one: a file in use stays, others leave their folder."""
        for path in paths:
            if os.path.basename(path) in self.refuse:
                raise LmpError("trash_failed", params={"name": os.path.basename(path)})
            os.unlink(path)
            self.binned.append(os.path.basename(path))

    def write(self, *files, root=None):
        """Create files; each is a relative path or (path, content). The content defaults to the path."""
        for item in files:
            rel, data = item if isinstance(item, tuple) else (item, item.encode())
            path = os.path.join(root or self.root, *rel.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)

    async def entry(self, rel, root=None, category="loras"):
        return await self.library.register_file(category, os.path.join(root or self.root, *rel.split("/")))

    def tree(self, root=None):
        """{relative path: content} of everything below a folder; folders end with "/"."""
        found, root = {}, root or self.root
        for folder, folders, names in os.walk(root):
            for name in folders:
                found[os.path.relpath(os.path.join(folder, name), root).replace(os.sep, "/") + "/"] = None
            for name in names:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    found[os.path.relpath(path, root).replace(os.sep, "/")] = f.read()
        return found

    def names(self, root=None):
        return sorted(name for name in self.tree(root) if not name.endswith("/"))

    async def refused(self, code, work, **params):
        with self.assertRaises(LmpError) as caught:
            await work
        self.assertEqual(caught.exception.code, code, caught.exception)
        for key, value in params.items():
            self.assertEqual(caught.exception.params.get(key), value)
        return caught.exception

    def other_drive(self):
        """Pretend that every folder is a drive of its own."""
        patched = mock.patch.object(fileops, "_same_drive", lambda folder, other: folder == other)
        patched.start()
        self.addCleanup(patched.stop)

    def fail_at(self, function, number, error):
        """The given call number (from 1) of a function of fileops raises."""
        real, calls = getattr(fileops, function), [0]

        def broken(*args):
            calls[0] += 1
            if calls[0] == number:
                raise error
            return real(*args)

        return mock.patch.object(fileops, function, broken)


class Rename(Base):
    FILES = ("a.safetensors", "a.json", "a.metadata.json", "a.civitai.info", "a.preview.png", "a.webp", "a.txt")

    async def test_everything_goes_along(self):
        self.write(*self.FILES, "ab.safetensors", "ab.json", "a.other.json", "a.log")
        entry = await self.entry("a.safetensors")
        await self.hasher.remember(entry.path, "aa")
        renamed = await self.ops.rename(entry, "水彩 #1 [50%] it's.safetensors")
        stem = "水彩 #1 [50%] it's"
        self.assertEqual(renamed.rel, stem + ".safetensors")
        self.assertEqual(self.tree(), {
            **{stem + name[1:]: name.encode() for name in self.FILES},
            **{name: name.encode() for name in ("ab.safetensors", "ab.json", "a.other.json", "a.log")}})
        self.assertEqual(list(self.library.known), [renamed.id])
        self.assertEqual((self.library.find(entry.id), self.library.moves), (renamed, {}))
        self.assertEqual(self.favorites.calls, [("moved", "a.safetensors", renamed.rel)])
        self.assertEqual(await self.hasher.cached(renamed.path), "aa")
        self.assertEqual(self.env.invalidated, ["loras"])

    async def test_bad_names_and_same_name(self):
        self.write("a.safetensors")
        entry = await self.entry("a.safetensors")
        for name in ("", " ", "b/c", "..", "b:c", "b.", "nul", ".hidden", ".safetensors", None, "x" * 181):
            await self.refused("bad_name", self.ops.rename(entry, name))
        self.assertEqual((await self.ops.rename(entry, "a")).id, entry.id)
        self.assertEqual(self.names(), ["a.safetensors"])
        self.assertEqual(list(self.library.known), [entry.id])

    async def test_only_the_case_changes(self):
        self.write("abc.safetensors", "abc.json")
        entry = await self.entry("abc.safetensors")
        await self.hasher.remember(entry.path, "aa")
        renamed = await self.ops.rename(entry, "ABC")
        self.assertEqual(self.names(), ["ABC.json", "ABC.safetensors"])
        self.assertEqual(list(self.library.known), [renamed.id])
        self.assertEqual(await self.hasher.cached(renamed.path), "aa")

    async def test_never_overwrites(self):
        for blocking in ("b.safetensors", "b.json", "b.preview.webp"):
            with self.subTest(blocking):
                self.write("a.safetensors", "a.json", "a.preview.png", blocking)
                before = self.tree()
                entry = await self.entry("a.safetensors")
                await self.refused("target_exists", self.ops.rename(entry, "b"), name=blocking)
                self.assertEqual(self.tree(), before)
                os.unlink(os.path.join(self.root, blocking))

    async def test_does_not_mix_the_data_of_two_models(self):
        self.write("a.safetensors", "a.json", "b.ckpt")
        before = self.tree()
        await self.refused("target_exists", self.ops.rename(await self.entry("a.safetensors"), "b"), name="b.ckpt")
        self.assertEqual(self.tree(), before)

    async def test_companions_of_a_twin_name_are_copied(self):
        self.write("a.safetensors", "a.ckpt", "a.json", "a.preview.png")
        await self.ops.rename(await self.entry("a.safetensors"), "b")
        self.assertEqual(self.tree(), {
            "b.safetensors": b"a.safetensors", "b.json": b"a.json", "b.preview.png": b"a.preview.png",
            "a.ckpt": b"a.ckpt", "a.json": b"a.json", "a.preview.png": b"a.preview.png"})
        # The twin follows: equal companions are no conflict, and nothing stays behind.
        await self.ops.rename(await self.entry("a.ckpt"), "b")
        self.assertEqual(self.names(), ["b.ckpt", "b.json", "b.preview.png", "b.safetensors"])

    async def test_a_companion_with_two_readings_stays_with_the_other_model(self):
        # "a.preview.png" is the cover of a.safetensors and also the plain picture of "a.preview.safetensors".
        self.write("a.safetensors", "a.preview.safetensors", "a.preview.png")
        result = await self.ops.delete([await self.entry("a.safetensors")])
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.names(), ["a.preview.png", "a.preview.safetensors"])

    async def test_a_failure_in_the_middle_changes_nothing(self):
        self.write(*self.FILES)
        entry, before = await self.entry("a.safetensors"), self.tree()
        for number in range(1, len(self.FILES) + 1):
            for error, code in ((PermissionError(errno.EACCES, "no"), "no_permission"),
                                (OSError(errno.EIO, "disk"), "file_error"),
                                (OSError(errno.ENOSPC, "full"), "disk_full")):
                with self.fail_at("_rename", number, error):
                    await self.refused(code, self.ops.rename(entry, "b"))
                self.assertEqual(self.tree(), before)
        self.assertEqual(list(self.library.known), [entry.id])
        self.assertEqual((self.favorites.calls, self.library.moves), ([], {}))

    @unittest.skipUnless(WINDOWS, "files in use can be renamed on other systems")
    async def test_files_in_use(self):
        self.write(*self.FILES)
        entry, before = await self.entry("a.safetensors"), self.tree()
        for name in self.FILES:
            with open(os.path.join(self.root, name), "rb"):
                await self.refused("file_in_use", self.ops.rename(entry, "b"), name=name)
            self.assertEqual(self.tree(), before)

    @unittest.skipUnless(WINDOWS, "files in use can be renamed on other systems")
    async def test_files_in_use_for_a_moment(self):
        self.write("a.safetensors", "a.json")
        entry = await self.entry("a.safetensors")
        scanner = open(os.path.join(self.root, "a.json"), "rb")
        asyncio.get_running_loop().call_later(0.1, scanner.close)
        await self.ops.rename(entry, "b")
        self.assertEqual(self.names(), ["b.json", "b.safetensors"])

    async def test_missing_file_and_offline_root(self):
        self.write("a.safetensors")
        entry = await self.entry("a.safetensors")
        os.unlink(entry.path)
        await self.refused("not_found", self.ops.rename(entry, "b"))
        os.rmdir(self.root)
        await self.refused("root_offline", self.ops.rename(entry, "b"))

    @unittest.skipUnless(WINDOWS, "path limit of Windows")
    async def test_path_too_long(self):
        folder = "d" * 60
        self.write(f"{folder}/a.safetensors", f"{folder}/a.preview.webp")
        entry, before = await self.entry(f"{folder}/a.safetensors"), self.tree()
        # The model alone would fit, its cover would not.
        room = 259 - len(os.path.join(self.root, folder, ".safetensors"))
        await self.refused("path_too_long", self.ops.rename(entry, "n" * room))
        self.assertEqual(self.tree(), before)

    async def test_the_caller_goes_away(self):
        self.write("a.safetensors", "a.json")
        entry, started, real = await self.entry("a.safetensors"), asyncio.Event(), fileops._transfer
        loop = asyncio.get_running_loop()

        def slow(*args):
            loop.call_soon_threadsafe(started.set)
            real(*args)

        with mock.patch.object(fileops, "_transfer", slow):
            waiting = asyncio.create_task(self.ops.rename(entry, "b"))
            await started.wait()
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            async with self.library.locks.hold(entry.path):  # the operation keeps the lock until it is complete
                self.assertEqual(self.names(), ["b.json", "b.safetensors"])
                self.assertEqual([e.rel for e in self.library.known.values()], ["b.safetensors"])


class Move(Base):
    async def move(self, *rels, folder="", root_index=0, **options):
        return await self.ops.move([await self.entry(rel) for rel in rels], root_index, folder, **options)

    async def test_into_a_new_folder(self):
        self.write("x/a.safetensors", "x/a.json", "b.safetensors", "x/keep.txt")
        result = await self.move("x/a.safetensors", "b.safetensors", folder="Flux.1 D/作者 A")
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.names(), ["Flux.1 D/作者 A/a.json", "Flux.1 D/作者 A/a.safetensors",
                                        "Flux.1 D/作者 A/b.safetensors", "x/keep.txt"])
        self.assertEqual({item["id"] for item in result["moved"]}, set(self.library.known))
        self.assertEqual(self.env.invalidated, ["loras"])

    async def test_one_problem_does_not_stop_the_others(self):
        self.write("a.safetensors", "b.safetensors", "c.safetensors", ("to/b.safetensors", b"other"))
        async def job(task):
            await self.move("a.safetensors", "b.safetensors", "c.safetensors", folder="to", task=task)
        task = self.tasks.start("file_ops", job)
        await task.wait()
        self.assertEqual((task.status, task.total, task.done, task.ok, task.failed), ("done", 3, 3, 2, 1))
        self.assertEqual(task.errors, [{"name": "b.safetensors", "code": "target_exists",
                                        "params": {"name": "b.safetensors"}}])
        self.assertEqual(len(task.result["moved"]), 2)
        self.assertEqual(task.result["errors"][0]["id"], entry_id(os.path.join(self.root, "b.safetensors")))
        self.assertEqual(self.tree()["to/b.safetensors"], b"other")
        self.assertIn("b.safetensors", self.tree())

    async def test_surprises_do_not_stop_the_others_either(self):
        self.write("a.safetensors", "b.safetensors", "c.safetensors")
        with mock.patch.object(self.favorites, "moved", side_effect=OSError(errno.ENOSPC, "no space for favorites.json")):
            result = await self.move("a.safetensors", folder="to")
        self.assertEqual((result["errors"], len(result["moved"])), ([], 1))
        self.assertEqual([entry.rel for entry in self.library.known.values()], ["to/a.safetensors"])

        real, calls = self.library.register_file, []

        async def register(category, path):
            calls.append(path)
            if len(calls) == 1:
                raise RuntimeError("surprise")
            return await real(category, path)

        entries = [await self.entry(f"{name}.safetensors") for name in "bc"]
        with mock.patch.object(self.library, "register_file", register), self.assertLogs("lora_manager_plus", "ERROR"):
            result = await self.ops.move(entries, 0, "to")
        self.assertEqual([(e["name"], e["code"]) for e in result["errors"]], [("b.safetensors", "internal")])
        self.assertEqual([item["old_id"] for item in result["moved"]], [entries[1].id])

    async def test_a_model_that_is_renamed_while_others_are_moved(self):
        self.write("a.safetensors", "b.safetensors")
        entries, real = [await self.entry("a.safetensors"), await self.entry("b.safetensors")], self.ops._relocate

        async def relocate(entry, target):
            if entry.stem == "a":
                await self.ops.rename(entries[1], "new name")
            return await real(entry, target)

        with mock.patch.object(self.ops, "_relocate", relocate):
            result = await self.ops.move(entries, 0, "to")
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.names(), ["to/a.safetensors", "to/new name.safetensors"])
        self.assertEqual([item["old_id"] for item in result["moved"]], [entry.id for entry in entries])

    async def test_cancel_between_two_models(self):
        self.write("a.safetensors", "b.safetensors")
        entries, real = [await self.entry("a.safetensors"), await self.entry("b.safetensors")], fileops._transfer
        async def job(task):
            def last(*args):
                task.cancelled = True
                real(*args)
            with mock.patch.object(fileops, "_transfer", last):
                await self.ops.move(entries, 0, "to", task=task)
        task = self.tasks.start("file_ops", job)
        await task.wait()
        self.assertEqual((task.status, task.done), ("cancelled", 1))
        self.assertEqual(self.names(), ["b.safetensors", "to/a.safetensors"])

    async def test_bad_targets(self):
        self.write("a.safetensors")
        self.env.add_root("loras", "gone", create=False)
        for folder in ("../x", "a//b", "C:/x", "/abs", "x/.hidden"):
            await self.refused("bad_name", self.move("a.safetensors", folder=folder))
        for index in (1, 2, -1, True, "0", None):
            result = await self.move("a.safetensors", root_index=index)
            want = "root_offline" if index == 1 and index is not True else "bad_root"
            self.assertEqual([e["code"] for e in result["errors"]], [want], index)
        self.assertEqual(self.names(), ["a.safetensors"])

    async def test_same_place(self):
        self.write("x/a.safetensors", "x/a.json")
        result = await self.move("x/a.safetensors", folder="x")
        self.assertEqual([item["old_id"] == item["id"] for item in result["moved"]], [True])
        self.assertEqual(self.names(), ["x/a.json", "x/a.safetensors"])
        self.assertEqual(len(self.library.known), 1)

    async def test_by_template(self):
        self.write("a.safetensors", "b.safetensors")
        a, b = await self.entry("a.safetensors"), await self.entry("b.safetensors")
        a.meta.update(base_model="SDXL 1.0", creator="a/b: c")
        result = await self.ops.move([a, b], 0, "ignored", use_template=True)
        self.assertEqual([(e["name"], e["code"]) for e in result["errors"]], [("b.safetensors", "no_model_info")])
        self.assertEqual(self.names(), ["SDXL 1.0/a_b_ c/a.safetensors", "b.safetensors"])

    def test_template_parts(self):
        def parts(template, **meta):
            meta = {**dict.fromkeys(sidecar.META_KEYS), **meta}
            return template_parts(template, SimpleNamespace(path="a", meta=meta))

        self.assertEqual(parts("{base_model}/{author}", base_model="Pony"), ["Pony"])
        self.assertEqual(parts("LoRA {type}/{first_tag}", tags=["style", "x"]), ["LoRA", "style"])
        self.assertEqual(parts("{base_model}/{kind}", base_model="Pony", tags=["detailed", "Style", "tool"]), ["Pony", "style"])
        self.assertEqual(parts("{base_model}/{kind}", base_model="Pony", tags=["base model", "anime"]), ["Pony"])
        self.assertEqual(parts("{base_model}/{kind}", base_model="Pony", tags=[None, {"name": "tool"}, " Style "]),
                         ["Pony", "style"])
        self.assertEqual(parts("{model_name} - {version_name}", model_name="con", version_name="v1."), ["con - v1"])
        self.assertEqual(parts("{author}", creator="..hidden/../"), ["hidden_.._"])
        self.assertEqual(parts("{author}", creator="{base_model}\\1", base_model="x"), ["{base_model}_1"])
        self.assertEqual(parts("", creator="a"), [])
        with self.assertRaises(LmpError):
            parts("{author}/{first_tag}", creator="...", tags=[])

    async def test_two_models_that_share_companions(self):
        self.write("a.safetensors", "a.ckpt", "a.json", "a.png")
        result = await self.move("a.safetensors", "a.ckpt", folder="to")
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.names(), ["to/a.ckpt", "to/a.json", "to/a.png", "to/a.safetensors"])

    async def test_folder_links_known_to_the_library(self):
        outside = os.path.join(os.path.dirname(self.root), "elsewhere")
        os.makedirs(outside)
        make_folder_link(self, outside, os.path.join(self.root, "link"))
        self.write("a.safetensors")
        result = await self.move("a.safetensors", folder="link/sub")
        self.assertEqual([e["code"] for e in result["errors"]], ["outside_root"])
        self.library.link_targets = (os.path.realpath(outside),)
        result = await self.move("a.safetensors", folder="link/sub")
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.names(outside), ["sub/a.safetensors"])

    async def test_a_model_link_keeps_its_target(self):
        self.write("a.json")
        self.write("real.safetensors", root=self.env.models_dir)
        try:
            os.symlink(os.path.join("..", "real.safetensors"), os.path.join(self.root, "a.safetensors"))
        except OSError:
            self.skipTest("no permission for links")
        result = await self.move("a.safetensors", folder="deep/er")
        self.assertEqual(result["errors"], [])
        moved = os.path.join(self.root, "deep", "er", "a.safetensors")
        self.assertTrue(os.path.islink(moved))
        self.assertEqual(self.names(), ["deep/er/a.json", "deep/er/a.safetensors"])
        self.assertEqual(self.tree()["deep/er/a.safetensors"], b"real.safetensors")


class MoveToAnotherDrive(Move):
    """The same rules hold when files must be copied; some more can go wrong."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.other_drive()

    async def test_copy_keeps_content_time_and_hash(self):
        data = os.urandom(300_000)
        self.write(("a.safetensors", data), "a.json")
        entry = await self.entry("a.safetensors")
        os.utime(entry.path, ns=(10**18, 10**18 + 700))
        await self.hasher.remember(entry.path, "aa")
        with mock.patch.object(fileops, "BLOCK", 65536):
            await self.ops.move([entry], 0, "to")
        self.assertEqual(self.tree(), {"to/": None, "to/a.safetensors": data, "to/a.json": b"a.json"})
        target = os.path.join(self.root, "to", "a.safetensors")
        self.assertEqual(os.stat(target).st_mtime_ns, 10**18 + 700)
        self.assertEqual(await self.hasher.cached(target), "aa")

    async def test_the_hash_comes_along_to_a_drive_with_coarse_times(self):
        self.write("a.safetensors")
        entry = await self.entry("a.safetensors")
        os.utime(entry.path, ns=(10**18, 10**18 + 700))
        await self.hasher.remember(entry.path, "aa")

        def copy(old, new, real=fileops._copy):
            result = real(old, new)
            os.utime(new, ns=(10**18, 10**18))  # like exFAT
            return result

        with mock.patch.object(fileops, "_copy", copy):
            self.assertEqual((await self.ops.move([entry], 0, "to"))["errors"], [])
        self.assertEqual(await self.hasher.cached(os.path.join(self.root, "to", "a.safetensors")), "aa")

    async def test_every_failure_leaves_the_source_alone(self):
        self.write("a.safetensors", "a.json", "a.png")
        before = self.tree()
        for function, calls in (("_copy", 3), ("_sha256", 3), ("_rename", 3), ("_delete_sources", 1)):
            for number in range(1, calls + 1):
                with self.subTest(function=function, number=number), \
                        self.fail_at(function, number, OSError(errno.EIO, "disk")):
                    result = await self.move("a.safetensors", folder="to/new")
                    self.assertEqual([e["code"] for e in result["errors"]], ["file_error"])
                    self.assertEqual(self.tree(), before)

    async def test_a_wrong_copy_is_found(self):
        self.write("a.safetensors")
        damage = (lambda fd: os.write(fd, b"?")) if WINDOWS else (lambda fd: os.pwrite(fd, b"?", 0))
        with mock.patch.object(fileops.os, "fsync", damage):
            result = await self.move("a.safetensors", folder="to")
        self.assertEqual([e["code"] for e in result["errors"]], ["copy_failed"])
        self.assertEqual(self.tree(), {"a.safetensors": b"a.safetensors"})

    async def test_no_space(self):
        self.write(("a.safetensors", bytes(1000)), ("a.json", bytes(10)))
        with mock.patch.object(fileops.shutil, "disk_usage", return_value=SimpleNamespace(free=1009)):
            result = await self.move("a.safetensors", folder="to")
        self.assertEqual([(e["code"], e["params"]) for e in result["errors"]],
                         [("disk_full", {"needed": 1010, "free": 1009})])
        self.assertEqual(self.names(), ["a.json", "a.safetensors"])

    @unittest.skipUnless(WINDOWS, "files in use can be deleted on other systems")
    async def test_files_in_use(self):
        self.write("a.safetensors", "a.json")
        before = self.tree()
        for name in ("a.safetensors", "a.json"):
            with open(os.path.join(self.root, name), "rb"), \
                    mock.patch.object(fileops, "_copy", wraps=fileops._copy) as copy:
                result = await self.move("a.safetensors", folder="to")
                self.assertNotIn(name, [os.path.basename(call.args[0]) for call in copy.call_args_list])
            self.assertEqual([(e["code"], e["params"]["name"]) for e in result["errors"]], [("file_in_use", name)])
            self.assertEqual(self.tree(), before)

    async def test_left_over_temp_file_of_a_crash(self):
        self.write("a.safetensors", ("to/a.safetensors.lmp-tmp", bytes(5000)))
        result = await self.move("a.safetensors", folder="to")
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.tree(), {"to/": None, "to/a.safetensors": b"a.safetensors"})

    async def test_the_system_finds_out_that_it_is_another_drive(self):
        self.write("a.safetensors", "a.json")

        def rename(old, new, real=fileops.no_overwrite_rename):
            if os.path.dirname(old) != os.path.dirname(new):
                raise OSError(errno.EXDEV, "other device")
            real(old, new)

        with mock.patch.object(fileops, "_same_drive", lambda *a: True), \
                mock.patch.object(fileops, "no_overwrite_rename", rename):
            result = await self.move("a.safetensors", folder="to")
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.names(), ["to/a.json", "to/a.safetensors"])


class CreateFolder(Base):
    async def test_create(self):
        self.assertEqual(await self.ops.create_folder("loras", 0, "Flux.1 D/新資料夾"), "Flux.1 D/新資料夾")
        self.assertTrue(os.path.isdir(os.path.join(self.root, "Flux.1 D", "新資料夾")))
        self.assertEqual(self.library.added_folders, [("loras", 0, "Flux.1 D/新資料夾")])
        await self.refused("target_exists", self.ops.create_folder("loras", 0, "Flux.1 D"))
        for folder in ("", None, "..", ".git", "a/../b"):
            await self.refused("bad_name", self.ops.create_folder("loras", 0, folder))
        await self.refused("bad_root", self.ops.create_folder("loras", 1, "a"))


class Delete(Base):
    async def test_model_and_companions(self):
        self.write("a.safetensors", "a.json", "a.preview.png", "a2.safetensors", "a2.json", "a.log")
        entry = await self.entry("a.safetensors")
        await self.hasher.remember(entry.path, "aa")
        self.assertEqual(await self.ops.delete([entry, entry]), {"deleted": [entry.id], "errors": []})
        self.assertEqual(self.names(), ["a.log", "a2.json", "a2.safetensors"])
        self.assertEqual(self.binned, ["a.safetensors", "a.json", "a.preview.png"])
        self.assertEqual((self.library.known, self.favorites.calls), ({}, [("forget", "a.safetensors")]))
        self.assertEqual(self.env.invalidated, ["loras"])
        self.assertIsNone(await self.db.run(lambda c: c.execute("SELECT * FROM hashes").fetchone()))

    async def test_permanent(self):
        self.write("a.safetensors", "a.json")
        entry = await self.entry("a.safetensors")
        await self.ops.delete([entry], permanent={entry.id})
        self.assertEqual((self.names(), self.binned), ([], []))

    async def test_companions_of_a_twin_name_stay(self):
        self.write("a.safetensors", "a.ckpt", "a.json")
        await self.ops.delete([await self.entry("a.safetensors")])
        self.assertEqual(self.names(), ["a.ckpt", "a.json"])
        await self.ops.delete([await self.entry("a.ckpt")])
        self.assertEqual(self.names(), [])

    async def test_nothing_is_deleted_without_a_bin(self):
        self.write("a.safetensors", "a.json")
        entry = await self.entry("a.safetensors")
        for blocked in ("a.safetensors", "a.json"):
            with mock.patch.object(fileops, "can_recycle", lambda path, bins: not path.endswith(blocked)):
                result = await self.ops.delete([entry])
            self.assertEqual((result["deleted"], result["errors"][0]["code"]), ([], "trash_unavailable"))
            self.assertEqual(self.names(), ["a.json", "a.safetensors"])

    async def test_failed_model_keeps_its_companions(self):
        self.write("a.safetensors", "a.json", "b.safetensors")
        a, b = await self.entry("a.safetensors"), await self.entry("b.safetensors")
        self.refuse = ("a.safetensors",)
        result = await self.ops.delete([a, b])
        self.assertEqual(result, {"deleted": [b.id], "errors": [
            {"id": a.id, "name": "a.safetensors", "code": "trash_failed", "params": {"name": "a.safetensors"}}]})
        self.assertEqual(self.names(), ["a.json", "a.safetensors"])
        self.assertEqual(list(self.library.known), [a.id])

    async def test_failed_companion_is_reported(self):
        self.write("a.safetensors", "a.json", "a.png")
        entry = await self.entry("a.safetensors")
        self.refuse = ("a.json",)
        result = await self.ops.delete([entry])
        self.assertEqual(result["deleted"], [entry.id])
        self.assertEqual([(e["code"], e["params"]) for e in result["errors"]],
                         [("companions_left", {"files": ["a.json"]})])
        self.assertEqual(self.names(), ["a.json"])

    @unittest.skipUnless(WINDOWS, "files in use can be deleted on other systems")
    async def test_file_in_use(self):
        self.write("a.safetensors", "a.json")
        entry = await self.entry("a.safetensors")
        with open(entry.path, "rb"):
            result = await self.ops.delete([entry], permanent={entry.id})
            with mock.patch.object(fileops, "recycle", side_effect=LmpError("file_in_use", status=409)):
                again = await self.ops.delete([entry])
        self.assertEqual([r["errors"][0]["code"] for r in (result, again)], ["file_in_use"] * 2)
        self.assertEqual(self.names(), ["a.json", "a.safetensors"])

    async def test_missing_file(self):
        self.write("a.safetensors", "a.json")
        entry = await self.entry("a.safetensors")
        os.unlink(entry.path)
        result = await self.ops.delete([entry])
        self.assertEqual([e["code"] for e in result["errors"]], ["not_found"])
        self.assertEqual(self.names(), ["a.json"])
        self.assertEqual((await self.ops.delete_preview([entry]))["items"][0]["files"], [])

    async def test_only_the_link_goes(self):
        self.write("real.safetensors", root=self.env.models_dir)
        target = os.path.join(self.env.models_dir, "real.safetensors")
        try:
            os.symlink(target, os.path.join(self.root, "a.safetensors"))
        except OSError:
            self.skipTest("no permission for links")
        entry = await self.entry("a.safetensors")
        self.assertTrue((await self.ops.delete_preview([entry]))["items"][0]["linked"])
        result = await self.ops.delete([entry])
        self.assertEqual((result["deleted"], self.names(), self.binned), ([entry.id], [], []))
        self.assertTrue(os.path.exists(target))

    async def test_preview(self):
        self.write("a.safetensors", "a.json", "b.safetensors", "b.ckpt", "b.json")
        a, b = await self.entry("a.safetensors"), await self.entry("b.safetensors")
        os.link(b.path, os.path.join(self.root, "c.safetensors"))
        before = self.tree()
        with mock.patch.object(fileops, "can_recycle", lambda path, bins: not path.endswith("a.json")):
            preview = await self.ops.delete_preview([a, b])
        self.assertEqual(preview, {"total": 32, "items": [
            {"id": a.id, "name": "a.safetensors", "root_index": 0, "folder": "", "files": ["a.safetensors", "a.json"],
             "size": 19, "recyclable": False, "linked": False},
            {"id": b.id, "name": "b.safetensors", "root_index": 0, "folder": "", "files": ["b.safetensors"],
             "size": 13, "recyclable": True, "linked": True}]})
        self.assertEqual(self.tree(), before)

    async def test_preview_of_two_models_that_share_companions(self):
        self.write("a.safetensors", "a.ckpt", "a.json", "a.png", "x/a.pt", "x/a.json", "x/a.ckpt")
        entries = [await self.entry(rel) for rel in ("a.safetensors", "x/a.pt", "a.ckpt")]
        files = [item["files"] for item in (await self.ops.delete_preview(entries))["items"]]
        self.assertEqual(files, [["a.safetensors"], ["a.pt"], ["a.ckpt", "a.json", "a.png"]])
        # Many models of one folder: each folder is read once, and Windows is asked once about each drive.
        bins = []
        with mock.patch.object(fileops, "can_recycle", lambda path, known: bins.append(known) or True), \
                mock.patch.object(fileops, "_Folder", wraps=fileops._Folder) as read:
            await self.ops.delete_preview(entries)
        self.assertEqual((read.call_count, len({id(known) for known in bins})), (2, 1))
        await self.ops.delete(entries)
        self.assertEqual(self.binned, [name for names in files for name in names])

    async def test_preview_while_a_companion_goes(self):
        self.write("a.safetensors", "a.json", "b.safetensors", "b.json", "c.safetensors", "c.json")
        entries = [await self.entry(f"{name}.safetensors") for name in "abc"]
        real = fileops._Folder

        def read(folder):  # they are deleted right after the folder was read
            here = real(folder)
            os.unlink(os.path.join(self.root, "b.json"))
            os.unlink(os.path.join(self.root, "c.safetensors"))
            return here

        with mock.patch.object(fileops, "_Folder", read):
            preview = await self.ops.delete_preview(entries)
        self.assertEqual([item["files"] for item in preview["items"]],
                         [["a.safetensors", "a.json"], ["b.safetensors"], []])

    async def test_a_model_that_gets_another_name_meanwhile(self):
        """What goes is the model that the user has chosen, not the one that has its name now."""
        self.write("a.safetensors", "x.safetensors", "x.json", "y.safetensors")
        a, x, y = [await self.entry(f"{name}.safetensors") for name in "axy"]

        async def deleted(entry):
            if entry is a:
                await self.ops.rename(x, "x old")
                await self.ops.rename(y, "x")

        result = await self.ops.delete([a, x], deleted=deleted)
        self.assertEqual(result, {"deleted": [a.id, x.id], "errors": []})
        self.assertEqual(self.tree(), {"x.safetensors": b"y.safetensors"})
        self.assertEqual(self.ops._going, [])

    async def test_another_file_that_takes_the_place_stays(self):
        self.write("a.safetensors", "x.safetensors")
        a, x = await self.entry("a.safetensors"), await self.entry("x.safetensors")

        async def deleted(_):
            self.write(("x.safetensors", b"just trained"))

        result = await self.ops.delete([a, x], deleted=deleted)
        self.assertEqual([(error["id"], error["code"]) for error in result["errors"]], [(x.id, "file_changed")])
        self.assertEqual(self.tree(), {"x.safetensors": b"just trained"})

    async def test_stop_while_a_model_is_in_use(self):
        self.write("a.safetensors", "b.safetensors")
        entries = [await self.entry("a.safetensors"), await self.entry("b.safetensors")]
        async with self.library.locks.hold(entries[0].path):  # its cover is being fetched, for example
            task = self.tasks.start("delete", lambda task: self.ops.delete(entries, task=task))
            while not task.total:
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.05)
            self.tasks.cancel(task.id)
        await task.wait()
        self.assertEqual((task.status, task.done, task.result["deleted"]), ("cancelled", 0, []))
        self.assertEqual(self.names(), ["a.safetensors", "b.safetensors"])

    async def test_favourites_that_cannot_be_written(self):
        self.write("a.safetensors", "b.safetensors")
        entries = [await self.entry("a.safetensors"), await self.entry("b.safetensors")]
        with mock.patch.object(self.favorites, "forget_file", side_effect=OSError(errno.ENOSPC, "full")):
            result = await self.ops.delete(entries)
        self.assertEqual((result["errors"], self.names(), self.library.known), ([], [], {}))

    async def test_task_and_stop_between_two_models(self):
        self.write("a.safetensors", "a.json", "b.safetensors", "c.safetensors")
        entries = [await self.entry(f"{name}.safetensors") for name in "abc"]
        self.refuse = ("a.json",)
        gone = []

        async def deleted(entry):
            gone.append(entry.stem)
            if entry.stem == "b":
                self.tasks.cancel(task.id)

        task = self.tasks.start("delete", lambda task: self.ops.delete(entries, task=task, deleted=deleted))
        await task.wait()
        self.assertEqual((task.status, task.total, task.done, task.ok, task.failed), ("cancelled", 3, 2, 1, 1))
        self.assertEqual([error["code"] for error in task.errors], ["companions_left"])
        self.assertEqual((gone, task.result["deleted"]), (["a", "b"], [entry.id for entry in entries[:2]]))
        self.assertEqual(self.names(), ["a.json", "c.safetensors"])


class Duplicates(Base):
    async def scan(self):
        task = self.ops.duplicates_scan("loras")
        await task.wait()
        self.assertEqual(task.status, "done")
        return task

    async def groups(self):
        return [sorted(item["name"] for item in group["items"]) for group in await self.ops.duplicates("loras")]

    async def test_groups(self):
        self.write(("a.pt", b"same"), ("x/b.pt", b"same"), ("c.pt", b"SAME"), ("d.pt", b"longer"), ("e.pt", b"longer"),
                   ("f.pt", b"alone here"))
        for rel in ("a.pt", "x/b.pt", "c.pt", "d.pt", "e.pt", "f.pt"):
            await self.entry(rel)
        self.assertEqual(await self.ops.duplicates("loras"), [])
        with mock.patch.object(self.hasher, "_hash", wraps=self.hasher._hash) as hashed:
            task = await self.scan()
        self.assertEqual(sorted(os.path.basename(c.args[0]) for c in hashed.call_args_list),
                         ["a.pt", "b.pt", "c.pt", "d.pt", "e.pt"])
        self.assertEqual((task.total, task.done, task.ok, task.result), (5, 5, 5, {"groups": 2}))
        self.assertEqual(await self.groups(), [["d", "e"], ["a", "b"]])
        group = (await self.ops.duplicates("loras"))[1]
        self.assertEqual((group["size"], len(group["sha256"]), group["items"][0]["linked"]), (4, 64, False))

    async def test_hard_links_are_one_item(self):
        self.write(("a.pt", b"same"), ("b.pt", b"same"))
        os.link(os.path.join(self.root, "a.pt"), os.path.join(self.root, "a2.pt"))
        a, a2 = await self.entry("a.pt"), await self.entry("a2.pt")
        await self.scan()
        self.assertEqual(await self.groups(), [])  # one file with two names is no duplicate
        b = await self.entry("b.pt")
        await self.scan()
        items = (await self.ops.duplicates("loras"))[0]["items"]
        self.assertEqual([(i["name"], i["linked"]) for i in items], [("a", True), ("b", False)])
        result = await self.ops.delete([a, a2, b])
        self.assertEqual([e["code"] for e in result["errors"]], ["last_copy"])
        self.assertEqual(list(self.tree().values()), [b"same"])

    async def test_one_copy_always_stays(self):
        files = [(f"{name}.pt", b"same") for name in "abc"]
        self.write(*files, ("a.json", b"{}"))
        entries = [await self.entry(rel) for rel, _ in files]
        await self.scan()
        result = await self.ops.delete(entries, permanent={e.id for e in entries})
        self.assertEqual(result["deleted"], [e.id for e in entries[1:]])
        self.assertEqual([(e["id"], e["code"]) for e in result["errors"]], [(entries[0].id, "last_copy")])
        self.assertEqual(self.names(), ["a.json", "a.pt"])
        # The same request again does not take it either; later it is an ordinary model.
        self.assertEqual({e["code"] for e in (await self.ops.delete(entries))["errors"]}, {"last_copy", "not_found"})
        self.assertEqual(self.names(), ["a.json", "a.pt"])
        with mock.patch.object(fileops, "SPARE_SECONDS", 0):
            self.assertEqual((await self.ops.delete(entries[:1]))["errors"], [])
        self.assertEqual(self.names(), [])

    async def test_the_other_copy_is_checked_again(self):
        def vanish(path):
            os.unlink(path)

        def change(path):
            with open(path, "ab") as f:
                f.write(b"!")

        for number, spoil in enumerate((vanish, change)):
            with self.subTest(spoil.__name__):
                a, b = f"a{number}.pt", f"b{number}.pt"
                self.write((a, b"same"), (b, b"same"))
                first, second = await self.entry(a), await self.entry(b)
                await self.scan()
                spoil(second.path)
                result = await self.ops.delete([first])
                self.assertEqual([e["code"] for e in result["errors"]], ["last_copy"])
                self.assertEqual((await self.ops.delete([first]))["deleted"], [])
                self.assertIn(a, self.names())
                with mock.patch.object(fileops, "SPARE_SECONDS", 0):
                    self.assertEqual((await self.ops.delete([first]))["deleted"], [first.id])

    async def test_a_copy_that_changed_itself_is_kept(self):
        self.write(("a.pt", b"same"), ("b.pt", b"same"))
        first = await self.entry("a.pt")
        await self.entry("b.pt")
        await self.scan()
        self.write(("a.pt", b"new unique content"))
        self.assertEqual([e["code"] for e in (await self.ops.delete([first]))["errors"]], ["last_copy"])
        self.assertEqual(self.tree()["a.pt"], b"new unique content")

    async def test_the_same_file_through_a_folder_link_is_no_copy(self):
        self.write(("real/a.pt", b"same"))
        make_folder_link(self, os.path.join(self.root, "real"), os.path.join(self.root, "link"))
        a, alias = await self.entry("real/a.pt"), await self.entry("link/a.pt")
        self.write(("b.pt", b"same"))
        b = await self.entry("b.pt")
        for entry in (a, alias, b):
            await self.hasher.sha256(entry.path)
        # The alias leads to the file that is about to go, so b is the only other copy.
        result = await self.ops.delete([b, a])
        self.assertEqual([(e["id"], e["code"]) for e in result["errors"]], [(b.id, "last_copy")])
        self.assertEqual(self.names(), ["b.pt"])

    async def test_requests_at_the_same_time(self):
        self.write(("a.pt", b"same"), ("b.pt", b"same"), ("c.pt", b"same"))
        entries = [await self.entry(f"{name}.pt") for name in "abc"]
        await self.scan()
        a, b, c = entries
        await asyncio.gather(self.ops.delete([a, b, c]), self.ops.delete([c, b, a]))
        self.assertEqual(len(self.names()), 1)

    async def test_a_model_that_another_deletion_will_take_is_no_copy(self):
        for name in ("x1", "other"):  # also after it got another name
            with self.subTest(name=name):
                self.write(("first.pt", b"first one"), ("x1.pt", b"same"), ("x2.pt", b"same"))
                first, x1, x2 = [await self.entry(f"{stem}.pt") for stem in ("first", "x1", "x2")]
                await self.scan()

                async def deleted(entry):
                    if entry is first:
                        await self.ops.rename(x1, name)
                        with mock.patch.object(fileops, "SPARE_SECONDS", 0):
                            result = await self.ops.delete([x2])
                        self.assertEqual([error["code"] for error in result["errors"]], ["last_copy"])

                self.assertEqual((await self.ops.delete([first, x1], deleted=deleted))["errors"], [])
                self.assertEqual(self.names(), ["x2.pt"])
                self.ops._spared.clear()

    async def test_many_copies_do_not_take_longer_and_longer(self):
        for i in range(10):
            self.write((f"a/{i}.pt", b"%d" % i), (f"b/{i}.pt", b"%d" % i))
        entries = {folder: [await self.entry(f"{folder}/{i}.pt") for i in range(10)] for folder in "ab"}
        await self.scan()
        with mock.patch.object(fileops, "real_location", wraps=fileops.real_location) as asked:
            self.assertEqual((await self.ops.delete(entries["b"]))["errors"], [])
        self.assertLessEqual(asked.call_count, 20)

    async def test_models_that_move_or_go_during_the_scan(self):
        self.write(*((f"{name}.pt", b"same") for name in "abcd"))
        entries = [await self.entry(f"{name}.pt") for name in "abcd"]
        real, seen = self.hasher.sha256, []

        async def sha256(path, **options):
            if not seen:
                await self.ops.move(entries[1:2], 0, "to")
                await self.ops.delete(entries[2:3])
            seen.append(os.path.relpath(path, self.root).replace(os.sep, "/"))
            return await real(path, **options)

        with mock.patch.object(self.hasher, "sha256", sha256):
            task = await self.scan()
        self.assertEqual(seen, ["a.pt", "to/b.pt", "d.pt"])
        self.assertEqual((task.total, task.done, task.ok, task.failed), (4, 4, 3, 0))
        self.assertEqual(await self.groups(), [["a", "b", "d"]])

    async def test_hash_follows_a_rename(self):
        self.write(("a.pt", b"same"), ("b.pt", b"same"))
        a = await self.entry("a.pt")
        await self.entry("b.pt")
        await self.scan()
        await self.ops.rename(a, "z")
        self.assertEqual(await self.groups(), [["b", "z"]])

    async def test_unreadable_file_and_cancel(self):
        self.write(("a.pt", b"same"), ("b.pt", b"same"), ("c.pt", b"same"))
        for name in "abc":
            await self.entry(f"{name}.pt")
        real = self.hasher.sha256

        async def sha256(path, **options):
            if path.endswith("a.pt"):
                raise PermissionError(errno.EACCES, "no", path)
            return await real(path, **options)

        with mock.patch.object(self.hasher, "sha256", sha256):
            task = await self.scan()
        self.assertEqual((task.ok, task.failed, task.errors[0]["code"]), (2, 1, "no_permission"))
        task = self.ops.duplicates_scan("loras")
        with self.assertRaises(LmpError):
            self.ops.duplicates_scan("loras")
        self.tasks.cancel(task.id)
        await task.wait()
        self.assertEqual((task.status, task.done), ("cancelled", 0))


class Cover(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.write("a.safetensors", "a.json", "a.png", "a.preview.png", "a.preview.jpeg")
        self.model = await self.entry("a.safetensors")

    def source(self, data):
        path = os.path.join(self.env.data_dir, "upload")
        with open(path, "wb") as f:
            f.write(data)
        return path

    async def test_image_then_video(self):
        entry = await self.ops.set_cover(self.model, self.source(PNG))
        self.assertEqual(self.names(), ["a.json", "a.png", "a.preview.webp", "a.safetensors"])
        self.assertEqual(self.tree()["a.preview.webp"], b"small \x89PNG")
        self.assertEqual(entry.preview, (os.path.join(self.root, "a.preview.webp"), "image"))
        await self.ops.set_cover(self.model, self.source(PNG + b"2"))
        entry = await self.ops.set_cover(self.model, self.source(MP4))
        self.assertEqual(self.names(), ["a.json", "a.png", "a.preview.mp4", "a.safetensors"])
        self.assertEqual((self.tree()["a.preview.mp4"], entry.preview[1]), (MP4, "video"))

    async def test_old_covers_go_to_the_recycle_bin(self):
        await self.ops.set_cover(self.model, self.source(PNG))
        self.assertEqual(self.binned, ["a.preview.png", "a.preview.jpeg"])
        await self.ops.set_cover(self.model, self.source(PNG + b"2"))
        self.assertEqual(self.binned[2:], ["a.preview.webp"])
        self.refuse = ("a.preview.webp",)
        before = self.tree()
        await self.refused("trash_failed", self.ops.set_cover(self.model, self.source(PNG)))
        self.assertEqual(self.tree(), before)

    async def test_old_covers_without_a_recycle_bin(self):
        """Only the one that we have fetched ourselves can be deleted for good."""
        self.write(("a.json", b"{}"))
        with mock.patch.object(fileops, "can_recycle", lambda *_: False):
            await self.ops.set_cover(self.model, self.source(PNG), by_user=False)
            before = {"a.preview (1).png": b"a.preview.png", "a.preview (1).jpeg": b"a.preview.jpeg"}
            self.assertEqual({name: self.tree().get(name) for name in before}, before)
            await self.ops.set_cover(self.model, self.source(MP4))
            self.assertEqual(self.names(), ["a.json", "a.png", "a.preview (1).jpeg", "a.preview (1).png",
                                            "a.preview.mp4", "a.safetensors"])
            await self.ops.set_cover(self.model, self.source(MP4 + b"2"))
        self.assertEqual((self.tree()["a.preview (1).mp4"], self.binned), (MP4, []))

    async def test_bad_files_change_nothing(self):
        before = self.tree()
        await self.refused("bad_media", self.ops.set_cover(self.model, self.source(b"<svg></svg>")))
        with mock.patch.object(FakeThumbs, "make", mock.AsyncMock(return_value=False)):
            await self.refused("bad_media", self.ops.set_cover(self.model, self.source(PNG)))
        self.assertEqual(self.tree(), before)

    @unittest.skipUnless(WINDOWS, "files in use can be deleted on other systems")
    async def test_old_cover_in_use(self):
        os.unlink(os.path.join(self.root, "a.preview.jpeg"))
        before = self.tree()
        with open(os.path.join(self.root, "a.preview.png"), "rb"):
            await self.refused("file_in_use", self.ops.set_cover(self.model, self.source(PNG)))
        self.assertEqual(self.tree(), before)

    @unittest.skipUnless(WINDOWS, "files in use can be deleted on other systems")
    async def test_one_of_two_old_covers_in_use(self):
        before = self.tree()
        with open(os.path.join(self.root, "a.preview.jpeg"), "rb"):
            await self.refused("file_in_use", self.ops.set_cover(self.model, self.source(PNG)))
        self.assertEqual(self.tree(), before)

    async def test_the_new_cover_gets_no_place(self):
        before = self.tree()
        with mock.patch.object(fileops, "replace_retry", side_effect=PermissionError(errno.EACCES, "no")):
            await self.refused("no_permission", self.ops.set_cover(self.model, self.source(PNG)))
        self.assertEqual(self.tree(), before)


class WithTheRealLibrary(Base):
    """Index, favourites and covers follow, with nothing faked but the recycle bin."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db = Database(os.path.join(self.env.data_dir, "lmp.db"))
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.hasher = Hasher(self.db, self.env)
        self.thumbs = Thumbs(os.path.join(self.env.data_dir, "thumbs"))
        self.addCleanup(self.thumbs.close)
        await self.start()

    async def start(self):
        """A new program run on the same files."""
        self.library = Library(self.env, self.db, self.settings, self.thumbs, self.tasks, lambda: "")
        self.addAsyncCleanup(self.library.close)
        self.favorites = self.library.favorites = Favorites(self.env.data_dir)
        self.ops = FileOps(self.env, self.library, self.hasher, self.favorites, self.tasks, self.settings, self.thumbs)
        await self.library.start()
        await self.ops.recover()

    async def test_a_move_that_was_cut_off(self):
        """The program ended after some steps. The next start finishes the move, favourite included."""
        files = ["old/a.safetensors", "old/a.json", "old/a.preview.png", "old/a.txt"]
        for case, (other_drive, steps, deleted) in enumerate([
                (False, 1, 0), (False, 2, 0), (False, 4, 0), (True, 4, 1), (True, 4, 3), (True, 4, 4)]):
            with self.subTest(other_drive=other_drive, steps=steps, deleted=deleted):
                old, new = f"old {case}", f"new {case}"
                self.write(*((f"{old}/a{name[5:]}", b'{"lmp": {"notes": "mine"}}' if name.endswith("json") else b"x")
                             for name in files), (f"{new}/a.safetensors.lmp-tmp", b"part"),
                           (f"{new}/a.txt.lmp-tmp", b"part"))
                entry = await self.entry(f"{old}/a.safetensors")
                self.favorites.set(entry, True)
                target = os.path.join(self.root, new, "a.safetensors")
                await self.library.begin_moves({target: entry})
                os.unlink(target + ".lmp-tmp")
                moves, _, _ = fileops._plan(entry.path, target)
                for source, place in moves[:steps]:
                    fileops._copy(source, place) if other_drive else fileops._rename(source, place)
                for source, _ in moves[:deleted]:
                    os.unlink(source)
                self.write((f"{new}/a.safetensors.lmp-tmp", b"part"))

                await self.start()
                self.assertEqual(self.names(), sorted(f"{new}/a{name[5:]}" for name in files))
                moved = self.library.get(entry_id(target))
                self.assertEqual((moved.meta["notes"], self.favorites.is_favorite(moved)), ("mine", True))
                self.assertEqual(self.library.entries("loras"), [moved])
                self.assertEqual(await self.library.unfinished_moves(), [])
                await self.ops.delete([moved])
                self.library._moved.clear()

    async def test_a_move_that_was_cut_off_before_the_model_was_in_its_place(self):
        self.write("a.safetensors", "a.json", ("to/a.safetensors.lmp-tmp", bytes(5000)))
        entry = await self.entry("a.safetensors")
        await self.library.begin_moves({os.path.join(self.root, "to", "a.safetensors"): entry})
        await self.start()
        self.assertEqual((self.names(), self.library.get(entry.id).id), (["a.json", "a.safetensors"], entry.id))
        # A file that was there already: the move had been refused.
        self.write(("to/a.safetensors", b"another"), ("to/a.json", b"{}"))
        await self.library.begin_moves({os.path.join(self.root, "to", "a.safetensors"): entry})
        before = self.tree()
        await self.start()
        self.assertEqual((self.tree(), await self.library.unfinished_moves()), (before, []))

    async def test_a_cut_off_move_of_a_model_that_shares_its_companions(self):
        self.write("a.safetensors", "a.ckpt", ("a.json", b'{"lmp": {"notes": "mine"}}'))
        entry = await self.entry("a.safetensors")
        target = os.path.join(self.root, "b.safetensors")
        await self.library.begin_moves({target: entry})
        os.rename(entry.path, target)
        await self.start()
        self.assertEqual(self.names(), ["a.ckpt", "a.json", "b.json", "b.safetensors"])
        self.assertEqual(self.library.get(entry_id(target)).meta["notes"], "mine")

    async def test_a_move_is_noted_while_it_runs(self):
        self.write("a.safetensors")
        entry = await self.entry("a.safetensors")
        loop, seen, real = asyncio.get_running_loop(), [], fileops._transfer

        def transfer(*args):
            seen.extend(asyncio.run_coroutine_threadsafe(self.library.unfinished_moves(), loop).result())
            return real(*args)

        with mock.patch.object(fileops, "_transfer", transfer):
            renamed = await self.ops.rename(entry, "b")
        self.assertEqual(seen, [("loras", entry.path, renamed.path)])
        self.assertEqual(await self.library.unfinished_moves(), [])

    async def test_a_name_with_half_an_emoji(self):
        """Windows allows it when a program cuts a name in the middle. The user must be able to repair it."""
        path = helpers.make_model(os.path.join(self.root, "cut \udcff.safetensors"))
        await self.library.scan("loras")
        entry = self.library.get(entry_id(path))
        await self.ops.edit(entry, lambda meta: {"notes": "cut \ud83d"})
        self.favorites.set(entry, True)
        await self.hasher.sha256(entry.path)
        renamed = await self.ops.rename(entry, "whole")
        self.assertEqual((self.names(), renamed.meta["notes"], self.favorites.is_favorite(renamed)),
                         (["whole.json", "whole.safetensors"], "cut \ud83d", True))
        helpers.make_model(path)
        await self.library.scan("loras")
        self.assertEqual((await self.ops.delete([self.library.get(entry.id)], permanent={entry.id}))["errors"], [])

    async def test_two_models_with_one_sidecar(self):
        for ext in ("safetensors", "ckpt"):
            self.write(f"a.{ext}")
        await self.library.scan("loras")
        first, second = (self.library.get(entry_id(os.path.join(self.root, f"a.{ext}"))) for ext in ("safetensors", "ckpt"))
        for entry, tag in ((first, "mine"), (second, "new")):
            await self.ops.edit(entry, lambda meta: {"tags": [*meta["tags"], tag]})
        self.assertEqual(sidecar.read_meta(first.path)["tags"], ["mine", "new"])

    async def test_favourites_of_the_same_file_in_two_roots(self):
        second = self.env.add_root("loras", "second")

        async def pair():
            entries = []
            for root in (self.root, second):
                self.write("style/x.safetensors", root=root)
                entries.append(await self.library.register_file("loras", os.path.join(root, "style", "x.safetensors")))
            self.favorites.set(entries[0], True)
            return entries

        first, copy = await pair()
        await self.ops.delete([copy])
        self.assertTrue(self.favorites.is_favorite(first))
        first, copy = await pair()
        moved = await self.ops.rename(copy, "y")
        self.assertTrue(self.favorites.is_favorite(first) and self.favorites.is_favorite(moved))
        await self.ops.delete([moved, first])
        self.assertEqual(self.favorites.list(), [])

    async def test_a_cover_of_the_user_is_marked(self):
        self.write("a.safetensors", "b.safetensors", "c.safetensors", ("c.json", b"{damaged"))
        source = os.path.join(self.env.data_dir, "cover")
        with open(source, "wb") as f:
            f.write(MP4)
        a, b, c = [await self.entry(f"{name}.safetensors") for name in "abc"]
        self.assertTrue((await self.ops.set_cover(a, source)).meta["user"]["own_cover"])
        self.assertIs((await self.ops.set_cover(b, source, by_user=False)).meta["user"]["own_cover"], False)
        self.assertIsNotNone((await self.ops.set_cover(c, source)).preview)
        self.assertEqual(self.names(), [
            "a.json", "a.preview.mp4", "a.safetensors", "b.json", "b.preview.mp4", "b.safetensors",
            "c.json", "c.preview.mp4", "c.safetensors"])

    async def test_notes_and_tags(self):
        ids = []
        for i in range(3):
            path = os.path.join(self.root, f"{i}.safetensors")
            helpers.make_model(path, seed=i)
            sidecar.write_user_meta(path, {"tags": ["old"]})
            ids.append(entry_id(path))
        await self.library.scan("loras")
        entries = [self.library.get(id) for id in ids]
        # Two changes at the same time: each one builds on the other.
        await asyncio.gather(*(self.ops.edit(entries[0], lambda meta, tag=tag: {"tags": [*meta["tags"], tag]})
                               for tag in "ab"))
        self.assertEqual(sorted(self.library.get(ids[0]).meta["tags"]), ["a", "b", "old"])
        os.unlink(entries[1].path)
        result = await self.ops.edit_many([*entries, entries[0]], lambda meta: {"notes": "x"})
        self.assertEqual((sorted(result["updated"]), [(e["id"], e["code"]) for e in result["errors"]]),
                         (sorted([ids[0], ids[2]]), [(ids[1], "not_found")]))
        self.assertEqual([self.library.get(id).meta["notes"] for id in (ids[0], ids[2])], ["x", "x"])

    async def test_what_is_known_about_a_file_follows_it(self):
        path = helpers.make_model(os.path.join(self.root, "x", "a.safetensors"))
        await self.library.scan("loras")
        entry = self.library.get(entry_id(path))
        sha256 = await self.hasher.sha256(path)
        await self.db.run(_remember_unknown, path_key(path), entry.size, entry.mtime_ns)

        async def known(entry):
            asked = (await self.db.run(_load_unknown, 0)).get(path_key(entry.path))
            return await self.hasher.cached(entry.path), asked == (entry.size, entry.mtime_ns)

        entry = await self.ops.rename(entry, "b")
        entry = self.library.get((await self.ops.move([entry], 0, "y"))["moved"][0]["id"])
        _, (moved,) = await self.ops.rename_folder("loras", "y", "z")
        entry = self.library.get(moved["id"])
        self.assertEqual(entry.rel, "z/b.safetensors")
        self.assertEqual(await known(entry), (sha256, True))
        # It does not count for another state of the file, also when nobody has scanned since.
        helpers.make_model(entry.path, seed=1, size=3000)
        entry = await self.ops.rename(entry, "c")
        self.assertEqual(await known(entry), (None, False))

    async def test_rename_a_folder_that_was_cut_off(self):
        """All that is known about its models follows, also when the index has forgotten the old places already."""
        for case, scanned in enumerate((False, True)):
            with self.subTest(scanned=scanned):
                paths = [helpers.make_model(os.path.join(self.root, f"old {case}", *name.split("/")), seed=i)
                         for i, name in enumerate(("a.safetensors", "deep/b.safetensors"))]
                await self.library.scan("loras")
                entries = [self.library.get(entry_id(path)) for path in paths]
                self.favorites.set(entries[1], True)
                hashes = [await self.hasher.sha256(path) for path in paths]
                await self.db.run(_remember_unknown, path_key(paths[0]), entries[0].size, entries[0].mtime_ns)
                new = [path.replace(f"old {case}", f"new {case}") for path in paths]
                await self.library.begin_moves(dict(zip(new, entries)))
                os.rename(os.path.join(self.root, f"old {case}"), os.path.join(self.root, f"new {case}"))
                if scanned:
                    await self.library.scan("loras")

                await self.start()
                self.assertEqual(await self.library.unfinished_moves(), [])
                moved = [self.library.find(entry.id) for entry in entries]
                self.assertEqual([entry.path for entry in moved], new)
                self.assertEqual([self.favorites.is_favorite(entry) for entry in moved], [False, True])
                self.assertEqual([await self.hasher.cached(path) for path in new], hashes)
                self.assertIn(path_key(new[0]), await self.db.run(_load_unknown, 0))
                self.assertEqual(len(self.library.query("loras", folder=f"old {case}")), 0)

    async def test_renaming_a_folder_is_noted_while_it_runs(self):
        paths = [helpers.make_model(os.path.join(self.root, "x", f"{name}.safetensors")) for name in "ab"]
        await self.library.scan("loras")
        loop, seen, real = asyncio.get_running_loop(), [], fileops._rename

        def rename(*args):
            seen.append(asyncio.run_coroutine_threadsafe(self.library.unfinished_moves(), loop).result())
            real(*args)

        with mock.patch.object(fileops, "_rename", rename):
            await self.ops.rename_folder("loras", "x", "y")
        self.assertEqual(sorted(seen[0]), [("loras", path, path.replace(os.sep + "x" + os.sep, os.sep + "y" + os.sep))
                                           for path in paths])
        with mock.patch.object(fileops, "_rename", side_effect=PermissionError(13, "no")):
            await self.refused("no_permission", self.ops.rename_folder("loras", "y", "z"))
        self.assertEqual(await self.library.unfinished_moves(), [])

    async def test_a_model_that_is_renamed_while_its_folder_waits(self):
        path = helpers.make_model(os.path.join(self.root, "x", "a.safetensors"))
        await self.library.scan("loras")
        entry = self.library.get(entry_id(path))
        self.favorites.set(entry, True)
        await asyncio.gather(self.ops.rename(entry, "b"), self.ops.rename_folder("loras", "x", "y"))
        moved = self.library.find(entry.id)
        self.assertEqual((self.names(), moved.rel, self.favorites.is_favorite(moved)),
                         (["y/b.safetensors"], "y/b.safetensors", True))

    async def known(self, folder, count=3):
        """Models with all that is known about them, and a function that checks it after they got other paths."""
        entries, hashes = [], []
        for i in range(count):
            path = helpers.make_model(os.path.join(self.root, *folder.split("/"), f"m{i}.safetensors"), seed=i)
            entry = await self.library.register_file("loras", path)
            self.favorites.set(entry, True)
            entries.append(entry)
            hashes.append(await self.hasher.sha256(path))

        async def check(folder):
            await self.library.scan("loras")
            found = [self.library.find(entry.id) for entry in entries]
            self.assertEqual([entry.rel for entry in found], [f"{folder}/m{i}.safetensors" for i in range(count)])
            self.assertEqual(self.names(), [entry.rel for entry in found])
            self.assertEqual([await self.hasher.cached(entry.path) for entry in found], hashes)
            self.assertEqual([self.favorites.is_favorite(entry) for entry in found], [True] * count)
            self.assertEqual(await self.library.unfinished_moves(), [])

        return entries, check

    async def test_a_folder_that_is_renamed_twice_at_the_same_time(self):
        """The second one finds the folder on the disk before the index knows it by its new name."""
        _, check = await self.known("x")
        scan, others = self.library.scan, []

        async def scan_later(*args):
            if not others:
                others.append(asyncio.create_task(self.ops.rename_folder("loras", "y", "z")))
                await asyncio.sleep(0.1)
            return await scan(*args)

        with mock.patch.object(self.library, "scan", scan_later):
            await self.ops.rename_folder("loras", "x", "y")
            folder, moved = await others[0]
        self.assertEqual((folder, len(moved)), ("z", 3))
        await check("z")

    async def test_a_folder_that_is_renamed_while_a_model_moves_into_it(self):
        entries, check = await self.known("x")
        register, others = self.library.register_file, []

        async def register_later(*args):
            if not others:
                others.append(asyncio.create_task(self.ops.rename_folder("loras", "y", "z")))
                await asyncio.sleep(0.1)
            return await register(*args)

        with mock.patch.object(self.library, "register_file", register_later):
            result = await self.ops.move(entries[:1], 0, "y")
        self.assertEqual(result["errors"], [])
        await others[0]
        await self.ops.move(entries[1:], 0, "z")
        await check("z")

    async def test_models_that_wait_for_their_folder(self):
        """They go on with the name that the folder has got, also when it only differs in letter case."""
        for new in ("y", "X"):
            with self.subTest(new=new):
                entries, check = await self.known("x", 1)
                _, renamed = await asyncio.gather(self.ops.rename_folder("loras", "x", new),
                                                  self.ops.rename(entries[0], "m"))
                self.assertEqual(renamed.rel, f"{new}/m.safetensors")
                await self.ops.rename(renamed, "m0")
                await check(new)
                entry = self.library.find(entries[0].id)
                await self.ops.delete([entry], permanent={entry.id})

    async def test_moves_into_a_folder_that_is_renamed(self):
        """The rest goes there under its new name, whether the user or the template has chosen the folder."""
        self.settings["path_template"] = "style/{base_model}"
        for by_template in (False, True):
            with self.subTest(by_template=by_template):
                paths = [helpers.make_model(os.path.join(self.root, f"{i}.safetensors"), seed=i) for i in range(3)]
                for path in paths:
                    sidecar.write_user_meta(path, {"base_model": "Pony"})
                await self.library.scan("loras")
                real, renamed = self.ops._relocate, []

                async def relocate(entry, place):  # the first one is there, the second one is about to follow
                    if len(renamed) == 1:
                        renamed.append(await self.ops.rename_folder("loras", "style", "new"))
                    elif not renamed:
                        renamed.append(None)
                    return await real(entry, place)

                entries = [self.library.get(entry_id(path)) for path in paths]
                with mock.patch.object(self.ops, "_relocate", relocate):
                    result = await self.ops.move(entries, 0, "style/Pony", use_template=by_template)
                self.assertEqual(result["errors"], [])
                self.assertEqual({entry.folder for entry in self.library.entries("loras")}, {"new/Pony"})
                self.assertEqual(os.listdir(self.root), ["new"])
                await self.ops.delete(self.library.entries("loras"))
                await self.ops.remove_folder("loras", "new")

    async def test_notes_and_a_cover_for_a_model_that_is_just_moving(self):
        path = helpers.make_model(os.path.join(self.root, "a.safetensors"))
        picture = helpers.make_png(os.path.join(self.env.data_dir, "c.png"))
        await self.library.scan("loras")
        entry, real, others = self.library.get(entry_id(path)), fileops._transfer, []
        loop = asyncio.get_running_loop()

        def transfer(*args):  # a big model on its way to another drive
            loop.call_soon_threadsafe(lambda: others.extend(map(asyncio.ensure_future, (
                self.ops.edit(entry, lambda meta: {"notes": "typed meanwhile"}), self.ops.set_cover(entry, picture)))))
            time.sleep(0.05)
            return real(*args)

        with mock.patch.object(fileops, "_transfer", transfer):
            await self.ops.move([entry], 0, "x")
        await asyncio.gather(*others)
        moved = self.library.find(entry.id)
        self.assertEqual((moved.folder, moved.meta["notes"]), ("x", "typed meanwhile"))
        self.assertEqual(self.names(), ["x/a.json", "x/a.preview.webp", "x/a.safetensors"])

    async def test_notes_and_moves_while_the_folder_is_renamed(self):
        """The index has lost the old names before it knows whose the new ones are."""
        entries, _ = await self.known("x")
        follow, others = self.ops._follow, []

        async def follow_later(old, new, *args):
            if not others:
                others.extend(map(asyncio.ensure_future, (
                    self.ops.edit(entries[1], lambda meta: {"notes": "typed meanwhile"}), self.ops.move(entries[2:], 0, "z"))))
                await asyncio.sleep(0.05)
            await follow(old, new, *args)

        with mock.patch.object(self.ops, "_follow", follow_later):
            await self.ops.rename_folder("loras", "x", "y")
        edited, result = await asyncio.gather(*others)
        self.assertEqual((edited.meta["notes"], edited.folder.partition("/")[0], result["errors"]), ("typed meanwhile", "y", []))
        self.assertEqual(self.library.find(entries[2].id).folder, "z")

    async def test_the_copy_that_stays_gets_what_the_user_has_written(self):
        paths = [os.path.join(self.root, f"{name}.safetensors") for name in "abcd"]
        for path in paths:
            helpers.make_model(path)
        a, b, c, d = paths
        sidecar.write_civitai_meta(a, {"model_id": 1, "version_id": 2, "tags": ["theirs"]})
        sidecar.write_user_meta(b, {"notes": "first", "strength_model": 0.65, "strength_clip": 0.5, "trained_words": ["mine"]})
        sidecar.write_user_meta(c, {"notes": "second", "strength_model": 1, "tags": ["mine"], "own_cover": True})
        await self.library.scan("loras")
        kept, *others = [self.library.get(entry_id(path)) for path in paths]
        self.favorites.set(others[2], True)
        result = await self.ops.delete(others, keep=kept)
        self.assertEqual((len(result["deleted"]), result["errors"]), (3, []))
        kept = self.library.get(kept.id)
        self.assertEqual(kept.meta["user"], {
            "notes": "first\n\nsecond", "strength_model": 0.65, "strength_clip": 0.5, "trained_words": ["mine"],
            "tags": ["mine"], "schema": 1})
        self.assertTrue(self.favorites.is_favorite(kept))

        # Nothing goes that could not be handed over, and nothing is written when there is nothing to say.
        for path in (b, c):
            helpers.make_model(path)
        sidecar.write_user_meta(b, {"notes": "new"})
        with open(os.path.join(self.root, "a.json"), "wb") as f:
            f.write(b"{damaged")
        await self.library.scan("loras")
        b, c = [self.library.get(entry_id(path)) for path in (b, c)]
        result = await self.ops.delete([b, c], keep=kept)
        self.assertEqual((result["deleted"], [error["code"] for error in result["errors"]]), ([c.id], ["sidecar_unreadable"]))

    async def test_what_the_user_has_written_about_both_copies(self):
        a, b, c = [helpers.make_model(os.path.join(self.root, f"{name}.safetensors")) for name in "abc"]
        with open(os.path.join(self.root, "b.json"), "w", encoding="utf-8") as f:  # as a webui writes it
            json.dump({"activation text": "hat, blue", "preferred weight": 0.7, "notes": "good"}, f)
        sidecar.write_user_meta(a, {"notes": "not good, but fast", "tags": ["1", "2"]})
        sidecar.write_user_meta(c, {"notes": "not good, but fast", "tags": ["2", "3"], "trained_words": ["mine"], "strength_model": 1})
        await self.library.scan("loras")
        kept, *others = [self.library.get(entry_id(path)) for path in (a, b, c)]
        for copy in others:
            self.assertEqual((await self.ops.delete([copy], keep=kept))["errors"], [])
        self.assertEqual(self.library.get(kept.id).meta["user"], {
            "notes": "not good, but fast\n\ngood", "tags": ["1", "2", "3"], "trained_words": ["hat, blue", "mine"],
            "strength_model": 0.7, "schema": 1})

    async def test_a_copy_that_gets_another_place_just_then_hands_over_too(self):
        a, b, c, d = [helpers.make_model(os.path.join(self.root, f"{name}.safetensors")) for name in "abcd"]
        for path in (b, d):
            sidecar.write_user_meta(path, {"notes": os.path.basename(path)})
        await self.library.scan("loras")
        a, b, c, d = [self.library.get(entry_id(path)) for path in (a, b, c, d)]
        real, loop, deletions = fileops._transfer, asyncio.get_running_loop(), []

        def transfer(*args):  # its files are at the new place, and the index does not know it yet
            result = real(*args)
            loop.call_soon_threadsafe(lambda: deletions.append(asyncio.ensure_future(self.ops.delete([b], keep=a))))
            time.sleep(0.05)
            return result

        self.favorites.set(b, True)
        with mock.patch.object(fileops, "_transfer", transfer):
            await self.ops.move([b], 0, "x")
        self.assertEqual((await deletions[0])["errors"], [])
        self.assertEqual((self.library.get(a.id).meta["notes"], self.favorites.is_favorite(a)), ("b.safetensors", True))

        async def deleted(entry):
            if entry is c:  # the user renames the next one, in another window
                await self.ops.rename(d, "d2")

        self.favorites.set(a, False)
        self.favorites.set(d, True)
        self.assertEqual((await self.ops.delete([c, d], deleted=deleted, keep=a))["errors"], [])
        self.assertEqual((self.library.get(a.id).meta["notes"], self.favorites.is_favorite(a)),
                         ("b.safetensors\n\nd.safetensors", True))
        self.assertEqual(self.names(), ["a.json", "a.safetensors"])

    async def test_the_copy_that_stays_gets_the_data_and_the_cover(self):
        about = {"model_id": 1, "version_id": 2, "model_name": "Hat", "tags": ["theirs"], "trained_words": ["hat"], "nsfw_level": 4}
        paths = [helpers.make_model(os.path.join(self.root, f"{name}.safetensors")) for name in "abcde"]
        for path in paths:
            await self.hasher.sha256(path)
        for path in paths[2:]:
            sidecar.write_civitai_meta(path, about)
            sidecar.write_user_meta(path, {"tags": ["mine"]})
            helpers.make_png(os.path.splitext(path)[0] + ".preview.png")
        self.write(("c.preview.png", PNG))  # not a whole picture: it keeps nothing from going
        helpers.make_model(paths[1], seed=1)  # another file has taken this name since the comparison
        await self.library.scan("loras")
        kept, replaced, *copies = [self.library.get(entry_id(path)) for path in paths]
        self.favorites.set(kept, True)

        with self.assertLogs("lora_manager_plus", "WARNING"):
            await self.ops.delete(copies[:1], keep=kept)
        self.assertEqual(self.names()[:2], ["a.json", "a.safetensors"])
        await self.ops.delete(copies[1:2], keep=kept)
        self.assertEqual([item["model_id"] for item in self.favorites.list()], [1])
        await self.ops.delete(copies[2:], keep=replaced)
        self.assertEqual(self.names(), ["a.json", "a.preview.webp", "a.safetensors", "b.json", "b.safetensors"])
        kept, replaced = self.library.get(kept.id), self.library.get(replaced.id)
        self.assertEqual({key: kept.meta[key] for key in about}, {**about, "tags": ["mine"]})
        self.assertEqual(kept.meta["user"], {"tags": ["mine"], "own_cover": True, "schema": 1})
        self.assertEqual(sidecar.civitai_meta(kept.path)["tags"], ["theirs"])
        self.assertEqual(self.library.by_version(2), [kept])
        self.assertEqual((replaced.meta["version_id"], replaced.meta["tags"]), (None, ["mine"]))

    async def test_the_copy_that_stays_gets_them_also_on_its_way_to_another_place(self):
        a, b = [helpers.make_model(os.path.join(self.root, f"{name}.safetensors")) for name in "ab"]
        for path in (a, b):
            await self.hasher.sha256(path)
        sidecar.write_civitai_meta(b, {"model_id": 1, "version_id": 2, "model_name": "Hat", "trained_words": ["hat"]})
        helpers.make_png(os.path.join(self.root, "b.preview.png"))
        await self.library.scan("loras")
        a, b = [self.library.get(entry_id(path)) for path in (a, b)]
        real, loop, deletions = fileops._transfer, asyncio.get_running_loop(), []

        def transfer(*args):  # its files are at the new place, and the index does not know it yet
            result = real(*args)
            loop.call_soon_threadsafe(lambda: deletions.append(asyncio.ensure_future(self.ops.delete([b], keep=a))))
            time.sleep(0.05)
            return result

        with mock.patch.object(fileops, "_transfer", transfer):
            moved = await self.ops.move([a], 0, "x")
        self.assertEqual((await deletions[0])["errors"], [])
        kept = self.library.get(moved["moved"][0]["id"])
        self.assertEqual((kept.meta["version_id"], kept.meta["model_name"], bool(kept.preview)), (2, "Hat", True))
        self.assertNotIn("trained_words", kept.meta["user"])

    async def test_a_folder_that_is_renamed_while_its_models_are_deleted(self):
        entries, _ = await self.known("x")

        async def deleted(entry):
            if entry is entries[0]:
                await self.ops.rename_folder("loras", "x", "y")

        result = await self.ops.delete(entries, deleted=deleted)
        self.assertEqual(result, {"deleted": [entry.id for entry in entries], "errors": []})
        self.assertEqual((self.names(), self.library.entries("loras"), self.favorites.list()), ([], [], []))

    async def test_a_folder_that_is_also_on_a_missing_drive(self):
        second = self.env.add_root("loras", "second")
        for root in (self.root, second):
            helpers.make_model(os.path.join(root, "x", "a.safetensors"))
        os.makedirs(os.path.join(second, "empty"))
        os.makedirs(os.path.join(self.root, "empty"))
        await self.library.scan("loras")
        os.rename(second, second + " off")  # nobody has looked since
        before = self.tree()
        for folder in ("x", "empty"):
            await self.refused("root_offline", self.ops.rename_folder("loras", folder, "y"), name=second)
        self.assertEqual(self.tree(), before)
        os.rename(second + " off", second)
        self.assertEqual(len((await self.ops.rename_folder("loras", "x", "y"))[1]), 2)

    @unittest.skipUnless(WINDOWS, "files in use can be moved on other systems")
    async def test_a_folder_with_a_file_in_use(self):
        path = helpers.make_model(os.path.join(self.root, "x", "deep", "a.safetensors"))
        await self.library.scan("loras")
        with open(path, "rb"):
            await self.refused("file_in_use", self.ops.rename_folder("loras", "x", "y"), name="a.safetensors")
        window = subprocess.Popen([sys.executable, "-c", "input()"], cwd=os.path.dirname(path), stdin=subprocess.PIPE)
        await self.refused("file_in_use", self.ops.rename_folder("loras", "x", "y"), name="deep")
        window.communicate(b"\n")
        held = open(path, "rb")  # as a virus scanner does, only for a moment
        with mock.patch.object(fileops, "_WAITS", (0, 0)), \
                mock.patch.object(fileops.time, "sleep", lambda _: held.close()):
            await self.ops.rename_folder("loras", "x", "y")
        self.assertEqual(self.names(), ["y/deep/a.safetensors"])

    @unittest.skipUnless(WINDOWS, "letter case matters on other systems")
    async def test_a_folder_that_two_roots_spell_differently(self):
        """For Windows it is the same folder, so it is one on the page too, and one new name fits both."""
        second = self.env.add_root("loras", "second")
        helpers.make_model(os.path.join(self.root, "SDXL", "Art", "a.safetensors"))
        helpers.make_model(os.path.join(second, "sdxl", "art", "b.safetensors"))
        await self.library.scan("loras")
        (node,) = self.library.folders("loras")["tree"]
        self.assertEqual((node["path"], node["count"], [(child["path"], child["count"]) for child in node["children"]]),
                         ("SDXL", 2, [("SDXL/Art", 2)]))
        for folder, recursive, count in (("SDXL", True, 2), ("sdxl/ART", False, 2), ("SDXL", False, 0)):
            self.assertEqual(len(self.library.query("loras", folder=folder, recursive=recursive)), count)
        self.assertEqual(len((await self.ops.rename_folder("loras", "SDXL", "Anime"))[1]), 2)
        self.assertEqual((os.listdir(self.root), os.listdir(second)), (["Anime"], ["Anime"]))

    @unittest.skipUnless(WINDOWS, "letter case matters on other systems")
    async def test_a_folder_in_another_letter_case(self):
        """The index keeps the spelling of the disk, whatever the caller wrote."""
        entries, check = await self.known("from")
        os.makedirs(os.path.join(self.root, "pony", "artist"))
        moved = (await self.ops.move(entries, 0, "Pony/Artist"))["moved"]
        self.assertEqual({self.library.get(item["id"]).folder for item in moved}, {"pony/artist"})
        await check("pony/artist")
        _, moved = await self.ops.rename_folder("loras", "PONY", "style")
        self.assertEqual(len(moved), 3)
        await check("style/artist")

    async def test_rename_a_folder(self):
        second = self.env.add_root("loras", "second")
        for root in (self.root, second):
            helpers.make_model(os.path.join(root, "風格", "deep", "a.safetensors"))
        helpers.make_model(os.path.join(self.root, "風格 2", "b.safetensors"))
        await self.library.scan("loras")
        old = {entry.id: entry for entry in self.library.query("loras", folder="風格")}
        self.favorites.set_many(old.values(), True)

        folder, moved = await self.ops.rename_folder("loras", "風格/deep", "Deep")  # on Windows the same folder
        self.assertEqual(folder, "風格/Deep")
        folder, moved = await self.ops.rename_folder("loras", "風格", "畫風")
        self.assertEqual((folder, len(moved)), ("畫風", 2))
        if WINDOWS:  # the change of case before kept the ids
            self.assertEqual({pair["old_id"] for pair in moved}, set(old))
        new = [self.library.get(pair["id"]) for pair in moved]
        self.assertEqual([self.library.find(pair["old_id"]) for pair in moved], new)
        self.assertEqual({entry.rel for entry in new}, {"畫風/Deep/a.safetensors"})
        self.assertTrue(all(map(self.favorites.is_favorite, new)) and len(self.favorites.list()) == 1)
        self.assertEqual([node["path"] for node in self.library.folders("loras")["tree"]], ["畫風", "風格 2"])

        # It is enough that one root has a folder of that name.
        os.makedirs(os.path.join(second, "taken"))
        before = self.tree()
        for folder in ("畫風", "風格 2"):
            await self.refused("target_exists", self.ops.rename_folder("loras", folder, "taken"))
        self.assertEqual(self.tree(), before)
        # Also when that root is offline and only its models are known.
        helpers.make_model(os.path.join(second, "away", "c.safetensors"))
        await self.library.scan("loras")
        os.rename(second, second + " off")
        await self.library.scan("loras")
        await self.refused("target_exists", self.ops.rename_folder("loras", "風格 2", "away"))
        os.rename(second + " off", second)
        await self.library.scan("loras")
        # When the second root refuses, the first one gets its old name back.
        real = fileops.no_overwrite_rename

        def rename(old, new):
            if old.startswith(second):
                raise PermissionError(13, "no")
            real(old, new)

        with mock.patch.object(fileops, "no_overwrite_rename", rename):
            await self.refused("no_permission", self.ops.rename_folder("loras", "畫風", "other"))
        self.assertEqual(self.tree(), before)
        await self.refused("not_found", self.ops.rename_folder("loras", "gone", "x"))
        for folder, name in (("", "x"), ("畫風", "a/b"), ("畫風", ".x"), ("..", "x")):
            await self.refused("bad_name", self.ops.rename_folder("loras", folder, name))

    async def test_remove_an_empty_folder(self):
        self.write("a/b/note.txt")
        os.makedirs(os.path.join(self.root, "empty", "deep"))
        await self.library.scan("loras")
        for folder in ("a", "a/b"):
            await self.refused("folder_not_empty", self.ops.remove_folder("loras", folder))
        await self.refused("bad_name", self.ops.remove_folder("loras", ""))
        await self.refused("not_found", self.ops.remove_folder("loras", "gone"))
        await self.ops.remove_folder("loras", "empty")
        self.assertEqual(self.tree(), {"a/": None, "a/b/": None, "a/b/note.txt": b"a/b/note.txt"})
        self.assertEqual([node["path"] for node in self.library.folders("loras")["tree"]], ["a"])

    async def test_life_of_a_model(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("needs Pillow")
        for name in ("a", "b"):
            helpers.make_model(os.path.join(self.root, f"{name}.safetensors"))
            sidecar.write_user_meta(os.path.join(self.root, f"{name}.safetensors"), {"notes": f"note {name}"})
        await self.library.scan("loras")
        a = self.library.get(entry_id(os.path.join(self.root, "a.safetensors")))
        self.favorites.set(a, True)

        a = await self.ops.rename(a, "水彩")
        await self.ops.create_folder("loras", 0, "empty/deep")
        moved = (await self.ops.move([a], 0, "SDXL/風格"))["moved"]
        a = self.library.get(moved[0]["id"])
        self.assertEqual((a.folder, a.stem, a.meta["notes"]), ("SDXL/風格", "水彩", "note a"))
        self.assertTrue(self.favorites.is_favorite(a))
        self.assertEqual(len(self.library.entries("loras")), 2)
        self.assertEqual([n["path"] for n in self.library.folders("loras")["tree"]], ["empty", "SDXL"])

        cover = helpers.make_png(os.path.join(self.env.data_dir, "big.png"), 900, 300)
        a = await self.ops.set_cover(a, cover)
        self.assertEqual((os.path.basename(a.preview), a.preview_type), ("水彩.preview.webp", "image"))
        with Image.open(a.preview) as image:
            self.assertEqual(image.size, (450, 150))

        await self.ops.duplicates_scan("loras").wait()
        (group,) = await self.ops.duplicates("loras")
        self.assertEqual(sorted(item["name"] for item in group["items"]), ["b", "水彩"])
        result = await self.ops.delete([self.library.get(item["id"]) for item in group["items"]])
        self.assertEqual((len(result["deleted"]), [e["code"] for e in result["errors"]]), (1, ["last_copy"]))
        (left,) = self.library.entries("loras")
        with mock.patch.object(fileops, "SPARE_SECONDS", 0):
            await self.ops.delete([left])
        self.assertEqual((self.library.entries("loras"), self.names(), self.favorites.list()), ([], [], []))
        self.assertEqual(await self.library.scan("loras"), 0)


def make_folder_link(test, target, link):
    if WINDOWS:
        import _winapi
        _winapi.CreateJunction(target, link)
        test.addCleanup(os.rmdir, link)  # before the temp folder goes: rmtree must not follow it
        return
    os.symlink(target, link, target_is_directory=True)


if __name__ == "__main__":
    unittest.main()
