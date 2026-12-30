import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from helpers import FakeEnv, LoopWatch, make_model, make_png

from lmp import library as library_module
from lmp import sidecar
from lmp.db import MEMORY, Database
from lmp.favorites import Favorites
from lmp.library import Library
from lmp.tasks import TaskManager
from lmp.thumbs import Thumbs
from lmp.util import LmpError, entry_id, join_inside


def setUpModule():
    logging.disable(logging.CRITICAL)


def tearDownModule():
    logging.disable(logging.NOTSET)


def link_folder(target, link):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(target, link)  # needs no special right, symlinks do
    else:
        os.symlink(target, link, target_is_directory=True)


class Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # unittest turns it on; it costs more than these tests
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = os.path.realpath(tmp.name)
        self.env = FakeEnv(self.base)
        self.root = self.env.roots("loras")[0]
        self.examples = os.path.join(self.env.models_dir, "lmp_examples")
        self.opened = []
        self.addAsyncCleanup(self.close_all)
        self.library = await self.open_library()

    async def open_library(self, db_path=None):
        """A new program run on the same folders."""
        db = Database(db_path or os.path.join(self.env.data_dir, "lmp.db"))
        await db.open()
        thumbs = Thumbs(os.path.join(self.env.data_dir, "thumbs"))
        self.tasks = TaskManager()
        library = Library(self.env, db, None, thumbs, self.tasks, lambda: self.examples)
        self.opened.append((library, self.tasks, thumbs, db))
        await library.start()
        return library

    async def close_all(self):
        while self.opened:
            library, tasks, thumbs, db = self.opened.pop()
            await tasks.close()
            await library.close()
            thumbs.close()
            await db.close()

    def model(self, rel, civitai=None, user=None, preview=False, root=None, **kwargs):
        path = make_model(os.path.join(root or self.root, *rel.split("/")), **kwargs)
        if civitai:
            sidecar.write_civitai_meta(path, civitai)
        if user:
            sidecar.write_user_meta(path, user)
        if preview:
            make_png(os.path.splitext(path)[0] + ".preview.png")
        return path

    def rels(self, category="loras", library=None):
        return sorted(e.rel for e in (library or self.library).entries(category))

    def one(self, rel, category="loras"):
        return next(e for e in self.library.entries(category) if e.rel == rel)


class Scan(Case):
    async def test_finds_models_with_their_data(self):
        path = self.model("風格/水 彩 #1 [a]'%.safetensors", {"model_id": 1, "version_id": 2, "model_name": "Water"}, preview=True)
        self.model("plain.safetensors", header={"__metadata__": {"ss_base_model_version": "sd_v1"}})
        for name in ("x.pkl", "x.gguf", "x.ckpt.lmp-part", "風格/x.txt", ".hidden/a.safetensors", "._a.safetensors"):
            Path(self.root, name).parent.mkdir(exist_ok=True)
            Path(self.root, name).write_bytes(b"x")
        self.assertEqual(await self.library.scan("loras"), 2)
        entry = self.one("風格/水 彩 #1 [a]'%.safetensors")
        stat = os.stat(path)
        self.assertEqual((entry.id, entry.path, entry.root, entry.folder, entry.stem),
                         (entry_id(path), path, self.root, "風格", "水 彩 #1 [a]'%"))
        self.assertEqual((entry.size, entry.mtime_ns, entry.dev, entry.ino, entry.offline),
                         (stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ino, False))
        self.assertEqual((entry.meta["model_name"], entry.preview_type), ("Water", "image"))
        self.assertEqual(self.one("plain.safetensors").meta["base_model"], "SD 1.5")
        self.assertIs(self.library.get(entry.id), entry)
        with self.assertRaises(LmpError) as caught:
            self.library.get("0" * 24)
        self.assertEqual((caught.exception.code, caught.exception.status), ("not_found", 404))

    async def test_only_changes_are_read(self):
        for name in "abcde":
            self.model(f"{name}.safetensors", {"model_id": 1, "model_name": name})
        await self.library.scan("loras")
        read = []
        real = sidecar.read_meta

        def spy(path, names):
            read.append(os.path.basename(path)[0])
            return real(path, names)

        with mock.patch.object(sidecar, "read_meta", spy):
            await self.library.scan("loras")
            self.assertEqual(read, [])
            os.unlink(os.path.join(self.root, "a.safetensors"))                                 # removed, sidecar left
            self.model("b.safetensors", size=4096)                                              # changed file
            sidecar.write_user_meta(os.path.join(self.root, "c.safetensors"), {"notes": "new"})  # changed sidecar only
            make_png(os.path.join(self.root, "d.preview.png"))                                  # new cover only
            self.model("sub/f.safetensors")                                                     # new file
            await self.library.scan("loras")
            self.assertEqual(sorted(read), ["b", "c", "d", "f"])
            read.clear()
            await self.library.scan("loras", force=True)
            self.assertEqual(sorted(read), ["b", "c", "d", "e", "f"])
        self.assertEqual(self.rels(), ["b.safetensors", "c.safetensors", "d.safetensors", "e.safetensors", "sub/f.safetensors"])
        self.assertEqual((self.one("b.safetensors").size, self.one("c.safetensors").meta["notes"]), (4096, "new"))
        self.assertIsNotNone(self.one("d.safetensors").preview)

    async def test_index_survives_a_restart(self):
        self.model("a/b.safetensors", {"model_id": 1, "version_id": 2}, {"notes": "n"}, preview=True)
        os.makedirs(os.path.join(self.root, "empty", "deep"))
        self.model("c.safetensors", root=self.env.roots("vae")[0])
        for category in ("loras", "vae"):
            await self.library.scan(category)
        before = self.one("a/b.safetensors")
        await self.close_all()
        self.library = await self.open_library()
        after = self.one("a/b.safetensors")
        for name in after.__slots__:
            self.assertEqual(getattr(after, name), getattr(before, name), name)
        self.assertEqual(self.rels("vae"), ["c.safetensors"])
        self.assertEqual([n["name"] for n in self.library.folders("loras")["tree"]], ["a", "empty"])
        with mock.patch.object(sidecar, "read_meta", side_effect=AssertionError("must not read")):
            await self.library.scan("loras")

    async def test_rows_of_a_removed_root_are_dropped(self):
        second = self.env.add_root("loras", "second")
        self.model("x.safetensors", root=second)
        self.model("y.safetensors")
        await self.library.scan("loras")
        await self.close_all()
        self.env._roots["loras"].pop()
        self.library = await self.open_library()
        self.assertEqual(self.rels(), ["y.safetensors"])

    async def test_folder_links_and_loops(self):
        outside = os.path.join(self.base, "elsewhere")
        self.model("deep/linked.safetensors", root=outside)
        self.model("a/real.safetensors")
        link_folder(outside, os.path.join(self.root, "a", "link"))
        link_folder(self.root, os.path.join(self.root, "a", "loop"))
        link_folder(self.root, os.path.join(outside, "back"))
        link_folder(os.path.join(self.root, "a"), os.path.join(self.root, "0 same as a"))
        await self.library.scan("loras")
        self.assertEqual(self.rels(), ["a/link/deep/linked.safetensors", "a/real.safetensors"])
        self.assertEqual(self.library.links("loras", 0), (outside,))
        with self.assertRaises(LmpError):
            join_inside(self.root, ["a", "link", "new"])
        join_inside(self.root, ["a", "link", "new"], self.library.links("loras", 0))

        # The drive behind the link is away: its models stay, marked offline, until it is back.
        os.rename(outside, outside + ".away")
        await self.library.scan("loras")
        entry = self.one("a/link/deep/linked.safetensors")
        self.assertTrue(entry.offline)
        self.assertEqual(self.library.links("loras", 0), (outside,))
        os.rename(outside + ".away", outside)
        await self.library.scan("loras")
        self.assertFalse(self.one("a/link/deep/linked.safetensors").offline)
        for link in ((self.root, "a", "link"), (self.root, "a", "loop"), (outside, "back"), (self.root, "0 same as a")):
            (os.rmdir if os.name == "nt" else os.unlink)(os.path.join(*link))
        await self.library.scan("loras")
        self.assertEqual(self.rels(), ["a/real.safetensors"])
        self.assertEqual(self.library.links("loras", 0), ())

    async def test_link_to_a_model_file(self):
        target = self.model("target.safetensors", root=os.path.join(self.base, "elsewhere"), size=3000)
        try:
            os.symlink(target, os.path.join(self.root, "link.safetensors"))
        except OSError:
            self.skipTest("no permission for links")
        await self.library.scan("loras")
        self.assertEqual((self.one("link.safetensors").size, self.one("link.safetensors").ino), (3000, os.stat(target).st_ino))

    async def test_offline_root(self):
        drive = self.env.add_root("loras", "drive")
        self.env.add_root("loras", "never there", create=False)
        self.model("sub/x.safetensors", {"model_id": 1}, preview=True, root=drive)
        self.model("y.safetensors")
        await self.library.scan("loras")
        os.rename(drive, drive + ".away")
        await self.library.scan("loras")
        self.assertEqual({e.rel: e.offline for e in self.library.entries("loras")}, {"sub/x.safetensors": True, "y.safetensors": False})
        card = self.library.to_card(self.one("sub/x.safetensors"))
        self.assertEqual((card["offline"], card["preview"]), (True, None))
        self.assertEqual([n["path"] for n in self.library.folders("loras")["tree"]], ["sub"])
        await self.close_all()
        self.library = await self.open_library()
        await self.library.scan("loras")
        self.assertTrue(self.one("sub/x.safetensors").offline)
        os.rename(drive + ".away", drive)
        with mock.patch.object(sidecar, "read_meta", side_effect=AssertionError("must not read")):
            await self.library.scan("loras")
        entry = self.one("sub/x.safetensors")
        self.assertEqual((entry.offline, entry.root_index), (False, 1))

    async def test_examples_folder_is_skipped(self):
        self.examples = os.path.join(self.root, "examples")
        self.model("examples/1/2/x.safetensors")
        self.model("y.safetensors")
        await self.library.scan("loras")
        self.assertEqual(self.rels(), ["y.safetensors"])

    async def test_one_folder_in_two_categories_and_nested_roots(self):
        self.env._roots["diffusion_models"].append(self.env.roots("checkpoints")[0])
        self.env._roots["checkpoints"].append(os.path.join(self.env.roots("checkpoints")[0], "sub"))
        path = self.model("sub/m.safetensors", {"model_id": 1, "version_id": 2}, root=self.env.roots("checkpoints")[0])
        for category in ("checkpoints", "diffusion_models"):
            await self.library.scan(category)
        self.assertEqual((self.rels("checkpoints"), self.rels("diffusion_models")), (["sub/m.safetensors"],) * 2)
        self.assertEqual(len(self.library.by_version(2)), 1)
        await self.close_all()
        self.library = await self.open_library()
        self.assertEqual((self.rels("checkpoints"), self.rels("diffusion_models")), (["sub/m.safetensors"],) * 2)
        sidecar.write_user_meta(path, {"notes": "n"})
        await self.library.refresh(self.one("sub/m.safetensors", "diffusion_models"))
        self.assertEqual(self.one("sub/m.safetensors", "checkpoints").meta["notes"], "n")
        await self.library.forget(entry_id(path))
        self.assertEqual((self.rels("checkpoints"), self.rels("diffusion_models"), self.library.by_model(1)), ([], [], []))

    async def test_changes_during_a_scan_win(self):
        paths = [self.model(f"{i}.safetensors") for i in range(4)]
        await self.library.scan("loras")
        for path in paths:
            sidecar.write_user_meta(path, {"notes": "from the scan"})
        real = library_module._survey

        def slow(*args):
            survey = real(*args)
            time.sleep(0.2)
            return survey

        with mock.patch.object(library_module, "_survey", slow):
            scan = asyncio.create_task(self.library.scan("loras"))
            await asyncio.sleep(0.1)
            self.assertTrue(self.library.scanning("loras"))
            os.unlink(paths[0])
            await self.library.forget(entry_id(paths[0]))
            os.rename(paths[1], os.path.join(self.root, "renamed.safetensors"))
            await self.library.forget(entry_id(paths[1]))
            await self.library.register_file("loras", os.path.join(self.root, "renamed.safetensors"))
            os.mkdir(os.path.join(self.root, "new"))
            self.library.add_folder("loras", 0, "new")
            await scan
        self.assertFalse(self.library.scanning("loras"))
        self.assertEqual([node["path"] for node in self.library.folders("loras")["tree"]], ["new"])
        self.assertEqual(self.rels(), ["2.safetensors", "3.safetensors", "renamed.safetensors"])
        self.assertEqual(self.one("2.safetensors").meta["notes"], "from the scan")

    async def test_thumbs_without_a_preview_are_swept(self):
        path = self.model("a.safetensors")
        cover = make_png(os.path.join(self.root, "a.preview.png"), 600, 300, noise=True)
        for category in self.env.category_keys():
            await self.library.scan(category)
        thumb = await self.opened[-1][2].cover(cover)
        os.utime(thumb, (1, 1))
        self.model("b.safetensors")
        await self.library.scan("loras")
        self.assertTrue(os.path.exists(thumb))
        for name in (path, cover):
            os.unlink(name)
        await self.library.scan("loras")
        self.assertFalse(os.path.exists(thumb))

    async def test_thumbs_of_others_stay(self):
        """Of categories that were not looked at yet, and those of the ComfyUI that was started first."""
        self.model("a.safetensors")
        covers = []
        for category in ("loras", "vae"):
            covers.append(make_png(os.path.join(self.env.roots(category)[0], "b.preview.png"), 600, 300, noise=True))
        self.model("b.safetensors", root=self.env.roots("vae")[0])
        thumb = await self.opened[-1][2].cover(covers[1])
        os.utime(thumb, (1, 1))
        await self.library.scan("loras")
        self.assertTrue(os.path.exists(thumb))
        second = await self.open_library(MEMORY)
        make_png(covers[0], 600, 300, noise=True)
        for category in self.env.category_keys():
            if category != "vae":
                await second.scan(category)
        os.unlink(covers[1])  # what it knows is not what the first one knows
        await second.scan("vae")
        self.assertTrue(os.path.exists(thumb))

    async def test_one_bad_file_does_not_hide_the_others(self):
        for name in "abc":
            self.model(f"{name}.safetensors")
        real = sidecar.read_meta

        def read_meta(path, *args, **options):
            if path.endswith("b.safetensors"):
                raise RuntimeError("a surprise")
            return real(path, *args, **options)

        with mock.patch.object(sidecar, "read_meta", read_meta):
            await self.library.scan("loras")
        self.assertEqual(self.rels(), ["a.safetensors", "c.safetensors"])
        await self.library.scan("loras")  # tried again
        self.assertEqual(self.rels(), ["a.safetensors", "b.safetensors", "c.safetensors"])

    async def test_half_an_emoji(self):
        """Other programs cut names and texts in the middle of one. SQLite cannot store it."""
        self.model("a.safetensors", {"model_id": 1, "version_id": 2, "model_name": "cut \ud83d"})
        self.model("cut \udcff.safetensors", user={"notes": "n"})
        self.model("z.safetensors")
        want = ["a.safetensors", "cut \udcff.safetensors", "z.safetensors"]
        await self.library.scan("loras")
        self.assertEqual(self.rels(), want)
        await self.close_all()
        self.library = await self.open_library()
        self.assertEqual(self.rels(), [want[0], want[2]])
        self.assertEqual(self.one("a.safetensors").meta["model_name"], "cut \ud83d")
        await self.library.scan("loras")
        self.assertEqual(self.rels(), want)


class Ensure(Case):
    async def finished(self):
        async def wait():
            while self.library.scanning("loras"):
                await asyncio.sleep(0.005)

        await asyncio.wait_for(wait(), 10)

    async def test_first_scan_is_a_task_and_shows_cards_early(self):
        count = library_module.WAVE + 10
        for i in range(count):
            self.model(f"{i}.safetensors")
        seen = []
        self.library.on_change.append(lambda category: seen.append((category, len(self.library.entries(category)))))
        await self.library.ensure("loras")
        await self.library.ensure("loras")
        self.assertTrue(self.library.scanning("loras"))
        self.assertEqual(self.library.entries("loras"), [])
        task, = self.tasks.list()
        self.assertEqual(task.kind, "scan")
        await task.wait()
        self.assertEqual((task.status, task.total, task.done), ("done", count, count))
        self.assertEqual(seen[0], ("loras", library_module.WAVE))
        self.assertEqual(len(self.library.entries("loras")), count)

        # Later looks are no tasks, and only when the last one is old enough.
        self.model("new.safetensors")
        await self.library.ensure("loras")
        self.assertFalse(self.library.scanning("loras"))
        await self.library.ensure("loras", max_age=0)
        self.assertTrue(self.library.scanning("loras"))
        await self.finished()
        self.assertEqual((len(self.library.entries("loras")), len(self.tasks.list())), (count + 1, 1))

    async def test_after_a_restart_the_rescan_is_quiet(self):
        self.model("a.safetensors")
        await self.library.scan("loras")
        await self.close_all()
        self.library = await self.open_library()
        self.model("b.safetensors")
        await self.library.ensure("loras")
        self.assertEqual((self.rels(), self.tasks.list()), (["a.safetensors"], []))
        await self.finished()
        self.assertEqual(self.rels(), ["a.safetensors", "b.safetensors"])

    async def test_cancelled_first_scan_goes_on_later(self):
        for i in range(library_module.WAVE + 1):
            self.model(f"{i}.safetensors")
        self.library.on_change.append(lambda _: self.tasks.cancel(self.tasks.list()[0].id))
        await self.library.ensure("loras")
        await self.tasks.list()[0].wait()
        self.assertEqual((self.tasks.list()[0].status, len(self.rels())), ("cancelled", library_module.WAVE))
        self.library.on_change.clear()
        await self.library.ensure("loras", max_age=0)
        self.assertEqual(self.tasks.list()[0].status, "running")
        await self.finished()
        self.assertEqual(len(self.rels()), library_module.WAVE + 1)

    async def test_unknown_category(self):
        for call in (self.library.ensure("configs"), self.library.scan("../x")):
            with self.assertRaises(LmpError):
                await call
        for call in (self.library.entries, self.library.query, self.library.facets, self.library.folders):
            with self.assertRaises(LmpError):
                call("configs")


class SingleFiles(Case):
    async def test_register_refresh_and_forget(self):
        await self.library.scan("loras")
        path = self.model("Flux.1 D/作者/a.safetensors", {"model_id": 5, "version_id": 6})
        changes = []
        self.library.on_change.append(changes.append)
        entry = await self.library.register_file("loras", path)
        self.assertEqual((entry.rel, entry.folder, self.env.invalidated, changes),
                         ("Flux.1 D/作者/a.safetensors", "Flux.1 D/作者", ["loras"], ["loras"]))
        self.assertEqual(self.library.by_version(6), [entry])
        self.assertEqual(self.library.by_filename("A.SafeTensors"), [entry])

        sidecar.write_civitai_meta(path, {"model_id": 7, "version_id": 8})
        make_png(os.path.splitext(path)[0] + ".png")
        fresh = await self.library.refresh(entry)
        self.assertEqual((fresh.meta["model_id"], fresh.preview_type), (7, "image"))
        self.assertIs(self.library.get(entry.id), fresh)
        self.assertEqual((self.library.by_version(6), self.library.by_model(5), self.library.by_model(7)), ([], [], [fresh]))

        # The next scan finds nothing to do, and a new program run knows the file.
        with mock.patch.object(sidecar, "read_meta", side_effect=AssertionError("must not read")):
            await self.library.scan("loras")
        await self.library.forget(entry.id)
        await self.library.forget(entry.id)
        self.assertEqual((self.rels(), self.library.by_model(7), self.library.by_filename("a.safetensors")), ([], [], []))
        await self.close_all()
        self.library = await self.open_library()
        self.assertEqual(self.rels(), [])

    async def test_register_refuses_what_is_not_there(self):
        with self.assertRaises(LmpError) as caught:
            await self.library.register_file("loras", os.path.join(self.root, "none", "x.safetensors"))
        self.assertEqual(caught.exception.code, "not_found")
        with self.assertRaises(LmpError) as caught:
            await self.library.register_file("loras", self.model("x.safetensors", root=self.base))
        self.assertEqual(caught.exception.code, "outside_root")

    async def test_favourite_after_a_rename(self):
        self.library.favorites = Favorites(self.env.data_dir)
        old = await self.library.register_file("loras", self.model("a.safetensors"))
        self.library.favorites.set(old, True)
        os.makedirs(os.path.join(self.root, "sub"))
        path = shutil.move(old.path, os.path.join(self.root, "sub", "b.safetensors"))
        await self.library.forget(old.id)
        new = await self.library.register_file("loras", path)
        self.library.favorites.moved(old, new)
        self.assertEqual(self.library.query("loras", favorites=True), [new])
        self.assertTrue(self.library.to_card(new)["favorite"])
        sidecar.write_civitai_meta(path, {"model_id": 3})
        linked = await self.library.refresh(new)
        self.assertTrue(self.library.to_card(linked)["favorite"])

    async def test_an_old_id_finds_the_model_after_a_rename(self):
        a, b = [await self.library.register_file("loras", self.model(f"{name}.safetensors")) for name in "ab"]
        self.assertIs(self.library.find(a.id), a)

        async def rename(entry, name):
            path = shutil.move(entry.path, os.path.join(self.root, name))
            new = await self.library.register_file("loras", path)
            self.library.moved(entry.id, new.id)
            await self.library.forget(entry.id)
            return new

        c = await rename(a, "c.safetensors")
        d = await rename(c, "d.safetensors")
        self.assertIs(self.library.find(a.id), d)
        with self.assertRaises(LmpError):
            self.library.get(a.id)
        back = await rename(d, "a.safetensors")  # a circle of names
        self.assertEqual([self.library.find(entry.id) for entry in (a, c, d)], [back] * 3)
        other = await rename(b, "d.safetensors")  # the place belongs to another model now
        self.assertIs(self.library.find(d.id), other)
        await self.library.forget(back.id)
        with self.assertRaises(LmpError):
            self.library.find(a.id)

    async def test_a_model_on_its_way_is_found_with_its_old_path(self):
        """A scan can find the new place before the move has ended."""
        a, other = [await self.library.register_file("loras", self.model(f"{name}.safetensors")) for name in "ab"]
        self.library.moved(a.id, other.id)  # an older model of this name went there: a is another one
        target = os.path.join(self.root, "c.safetensors")
        await self.library.begin_moves({target: a})
        os.rename(a.path, target)
        await self.library.scan("loras")
        with self.assertRaises(LmpError):
            self.library.get(a.id)
        self.assertIs(self.library.find(a.id), a)
        new = self.library.get(entry_id(target))
        self.library.moved(a.id, new.id)
        self.assertIs(self.library.find(a.id), new)
        await self.library.end_moves([a.path])
        self.assertIs(self.library.find(a.id), new)

        await self.library.begin_moves({a.path: new})  # a move that fails
        await self.library.end_moves([new.path])
        await self.library.forget(new.id)
        with self.assertRaises(LmpError):
            self.library.find(new.id)

    async def test_new_empty_folder(self):
        await self.library.scan("loras")
        self.library.add_folder("loras", 0, "新/夾")
        self.assertEqual(self.library.folders("loras")["tree"],
                         [{"path": "新", "name": "新", "count": 0, "children": [
                             {"path": "新/夾", "name": "夾", "count": 0, "children": []}]}])


class Query(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        second = self.env.add_root("loras", "second")
        self.model("a/one.safetensors", {
            "model_id": 1, "version_id": 10, "model_name": "Alpha Style", "version_name": "v1", "base_model": "Pony",
            "tags": ["style", "anime"], "trained_words": ["blue sky"], "creator": "Mika", "content_type": "LORA",
            "published_at": "2024-01-01T00:00:00.000Z", "download_date": "2025-05-05 00:00:00", "nsfw_level": 2},
            {"strength_model": 0.8, "strength_clip": 0.5}, preview=True, size=3000)
        self.model("a/b/two.safetensors", {
            "model_id": 1, "version_id": 11, "model_name": "Alpha Style", "base_model": "Pony", "tags": ["style"],
            "published_at": "2024-06-01T00:00:00.000Z", "download_date": "2025-04-01 00:00:00"}, size=2000)
        self.model("a/three.safetensors", {"model_id": 1, "version_id": 12, "base_model": "SDXL 1.0", "tags": ["anime"],
                                           "published_at": "2025-01-01T00:00:00.000Z"}, root=second, size=5000)
        zoo = self.model("zoo.safetensors", user={"notes": "Für 貓"}, size=1000)
        os.utime(zoo, (10**9, 10**9))
        await self.library.scan("loras")

    def stems(self, **filters):
        return [e.stem for e in self.library.query("loras", **filters)]

    async def test_order(self):
        self.assertEqual(self.stems(), ["three", "two", "one", "zoo"])
        self.assertEqual(self.stems(order="asc"), ["zoo", "one", "two", "three"])
        self.assertEqual(self.stems(sort="added"), ["three", "one", "two", "zoo"])
        self.assertEqual(self.stems(sort="name", order="asc"), ["one", "three", "two", "zoo"])
        self.assertEqual(self.stems(sort="name"), ["zoo", "two", "three", "one"])
        self.assertEqual(self.stems(sort="size"), ["three", "one", "two", "zoo"])
        self.assertEqual(self.stems(sort="title", order="asc"), ["one", "two", "three", "zoo"])

    async def test_filters(self):
        cases = [
            ({"search": "ALPHA mika"}, ["one"]), ({"search": "blue"}, ["one"]), ({"search": "FÜR 貓"}, ["zoo"]),
            ({"search": "pony two"}, ["two"]), ({"search": "nothing"}, []), ({"search": "  "}, ["three", "two", "one", "zoo"]),
            ({"search": "Two.safetensors"}, ["two"]), ({"search": "a\\b\\two.safetensors"}, ["two"]),
            ({"search": '"C:\\models\\loras\\zoo.safetensors" '}, ["zoo"]), ({"search": "safetensors"}, []),
            ({"folder": "a"}, ["three", "two", "one"]), ({"folder": "a", "recursive": False}, ["three", "one"]),
            ({"recursive": False}, ["zoo"]), ({"folder": "a/b"}, ["two"]), ({"folder": "b"}, []),
            ({"base_models": ["Pony", "SD 1.5"]}, ["two", "one"]),
            ({"tags": ["style", "anime"]}, ["one"]), ({"tags": ["style", "anime"], "tag_mode": "any"}, ["three", "two", "one"]),
            ({"missing_info": True}, ["three", "two", "zoo"]), ({"outdated": True}, ["one"]),
            ({"favorites": True}, []), ({"updates": True}, []), ({"examples_missing": True}, ["three", "two", "one"]),
        ]
        for filters, want in cases:
            self.assertEqual(self.stems(**filters), want, filters)

    async def test_state_of_other_modules(self):
        states = {10: {"state": "done"}, 11: {"state": "partial"}, 12: {"state": "running"}}
        self.library.examples_for = states.get
        self.library.updates_for = {10: {"version_id": 11, "version_name": "in"}, 12: {"version_id": 99, "version_name": "new"}}.get
        self.assertEqual(self.stems(examples_missing=True), ["two"])
        self.assertEqual(self.stems(updates=True), ["three"])
        del states[12]
        self.assertEqual(self.stems(examples_missing=True), ["three", "two"])
        card = self.library.to_card(self.one("a/three.safetensors"))
        self.assertEqual((card["update"], card["examples"]), ({"version_id": 99, "version_name": "new"}, None))

    async def test_facets(self):
        def names(facet):
            return [(item["name"], item["count"]) for item in facet]

        facets = self.library.facets("loras")
        self.assertEqual(names(facets["base_models"]), [("Pony", 2), ("SDXL 1.0", 1)])
        self.assertEqual(names(facets["tags"]), [("anime", 2), ("style", 2)])
        facets = self.library.facets("loras", base_models=["Pony"], tags=["anime"])
        self.assertEqual(names(facets["base_models"]), [("Pony", 1), ("SDXL 1.0", 1)])
        self.assertEqual(names(facets["tags"]), [("anime", 1), ("style", 1)])
        facets = self.library.facets("loras", tags=["anime"], tag_mode="any", sort="name", order="asc")
        self.assertEqual(names(facets["tags"]), [("anime", 2), ("style", 2)])
        facets = self.library.facets("loras", search="zoo", base_models=["Pony"], tags=["style"])
        self.assertEqual((names(facets["base_models"]), names(facets["tags"])), ([("Pony", 0)], [("style", 0)]))

    async def test_folder_tree(self):
        os.makedirs(os.path.join(self.root, "Empty", "inner"))
        await self.library.scan("loras")
        folders = self.library.folders("loras")
        self.assertEqual((folders["root_count"], folders["total"]), (1, 4))
        self.assertEqual(folders["tree"], [
            {"path": "a", "name": "a", "count": 3, "children": [{"path": "a/b", "name": "b", "count": 1, "children": []}]},
            {"path": "Empty", "name": "Empty", "count": 0, "children": [
                {"path": "Empty/inner", "name": "inner", "count": 0, "children": []}]}])
        os.rmdir(os.path.join(self.root, "Empty", "inner"))
        await self.library.scan("loras")
        self.assertEqual(self.library.folders("loras")["tree"][1]["children"], [])

    async def test_authors_and_kinds_below_the_base_models(self):
        def about(base_model, creator, *tags):
            return {"base_model": base_model, "creator": creator, "tags": list(tags)}

        for root in self.env.roots("loras"):
            shutil.rmtree(root)
            os.makedirs(os.path.join(root, "empty"))
        for name, civitai in {
            "a": about("Pony", "Zoe", "detailed", "Style"), "b": about("Pony", "amy", "character"),
            "c": about("Pony", "amy", "style", "tool"), "sub/d": about("Pony", None, "anime"),
            "e": about("SD/XL", None, "base model"), "f": None,
        }.items():
            self.model(f"{name}.safetensors", civitai)
        await self.library.scan("loras")

        def tree(by):
            found = self.library.folders("loras", by)
            self.assertEqual(found["total"], 6)
            return [(node["name"], node["count"], [(child["name"], child["count"]) for child in node["children"]])
                    for node in found["tree"]]

        self.assertEqual(tree("author"), [("Pony", 4, [("amy", 2), ("Zoe", 1), ("?", 1)]), ("SD\u2215XL", 1, []), ("?", 1, [])])
        self.assertEqual(tree("kind"), [("Pony", 4, [("character", 1), ("style", 2), ("?", 1)]), ("SD\u2215XL", 1, []), ("?", 1, [])])
        for by in ("author", "kind", "folder"):  # every row leads to as many models as it says
            nodes = self.library.folders("loras", by)["tree"]
            while nodes:
                node = nodes.pop()
                nodes.extend(node["children"])
                self.assertEqual(len(self.library.query("loras", folder=node["path"], by=by)), node["count"], node["path"])
        found = self.library.query("loras", folder="Pony/style", by="kind", search="zoe")
        self.assertEqual([entry.stem for entry in found], ["a"])
        self.assertEqual(self.library.facets("loras", folder="Pony/amy", by="author")["tags"],
                         [{"name": "character", "count": 1}, {"name": "style", "count": 1}, {"name": "tool", "count": 1}])

    async def test_card_and_detail(self):
        entry = self.one("a/one.safetensors")
        card = json.loads(json.dumps(self.library.to_card(entry)))
        self.assertEqual(set(card), {
            "id", "category", "name", "file_name", "folder", "root_index", "size", "mtime", "offline", "title",
            "version_name", "base_model", "content_type", "creator", "tags", "trigger_words", "model_id", "version_id",
            "civitai_url", "published_at", "download_date", "favorite", "has_notes", "nsfw_level", "preview", "update",
            "outdated", "strength_model", "strength_clip", "syntax", "syntax_name", "examples"})
        self.assertEqual((card["title"], card["file_name"], card["folder"], card["nsfw_level"], card["outdated"]),
                         ("Alpha Style", "one.safetensors", "a", 2, True))
        self.assertEqual(card["civitai_url"], "https://civitai.red/models/1?modelVersionId=10")
        self.assertEqual(card["preview"], {
            "url": f"models/{entry.id}/preview?v={entry.preview_mtime}",
            "full_url": f"models/{entry.id}/preview?full=1&v={entry.preview_mtime}", "type": "image"})
        self.assertEqual((card["syntax"], card["syntax_name"]), ("<lora:one:0.8:0.5>", "one"))
        plain = self.library.to_card(self.one("zoo.safetensors"))
        self.assertEqual((plain["title"], plain["preview"], plain["civitai_url"], plain["has_notes"], plain["syntax"], plain["mtime"]),
                         ("zoo", None, None, True, "<lora:zoo:1>", 10**9))
        detail = self.library.detail(entry)
        self.assertEqual((detail["abs_path"], detail["companions"], detail["user"]["strength_model"], detail["header"]),
                         (entry.path, ["one.json", "one.preview.png"], 0.8, {}))
        self.assertEqual(self.library.detail(self.one("zoo.safetensors"))["notes"], "Für 貓")

    async def test_syntax_of_a_name_that_is_used_twice(self):
        await self.library.register_file("loras", self.model("c/ONE.safetensors", user={"strength_model": 1.0, "strength_clip": 1}))
        self.assertEqual(self.library.to_card(self.one("a/one.safetensors"))["syntax_name"], "a/one")
        self.assertEqual(self.library.to_card(self.one("c/ONE.safetensors"))["syntax"], "<lora:c/ONE:1>")
        await self.library.forget(self.one("c/ONE.safetensors").id)
        self.assertEqual(self.library.to_card(self.one("a/one.safetensors"))["syntax_name"], "one")
        embedding = await self.library.register_file("embeddings", self.model("neg.safetensors", root=self.env.roots("embeddings")[0]))
        checkpoint = await self.library.register_file("checkpoints", self.model("c.safetensors", root=self.env.roots("checkpoints")[0]))
        self.assertEqual([self.library.to_card(e)["syntax"] for e in (embedding, checkpoint)], ["embedding:neg", ""])


class Large(Case):
    """10,000 models in the database, no files on disk."""

    COUNT = 10_000

    def fill(self, conn):
        rows = []
        for i in range(self.COUNT):
            rel = f"Base {i // 2 % 12}/作者 {i % 300}/model name {i}.safetensors"
            meta = {**dict.fromkeys(sidecar.META_KEYS), "sha256": f"{i:064x}", "model_id": i // 2 + 1, "version_id": i + 1,
                    "model_name": f"Model 模型 {i // 2}", "version_name": f"v{i}", "base_model": f"Base {i // 2 % 12}",
                    "base_model_source": "civitai", "content_type": "LORA", "creator": f"author{i % 300}",
                    "tags": [f"tag{i % 40}", f"tag{i % 700}", "style"], "trained_words": [f"trigger {i}, long prompt text here"],
                    "published_at": f"2025-{i % 12 + 1:02}-{i % 28 + 1:02}T10:00:00.000Z", "download_date": "2025-06-01 10:00:00",
                    "notes": "some words " * (i % 5), "user": {}}
            rows.append((f"loras/{i:024x}", "loras", self.root, rel, 1000 + i, 1_700_000_000_000_000_000 + i, "1", str(i), "s",
                         json.dumps({"meta": meta, "preview": f"model name {i}.preview.webp", "preview_mtime": i})))
        conn.executemany("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?)", rows)

    async def test_load_and_query_are_fast(self):
        await self.opened[-1][3].run(self.fill)
        stalls = []
        for _ in range(3):  # other programs may disturb one try
            await self.close_all()
            async with LoopWatch() as watch:
                self.library = await self.open_library()
            stalls.append(watch.longest)
            if watch.longest < 100:
                break
        self.assertEqual(len(self.library.entries("loras")), self.COUNT)
        self.assertLess(min(stalls), 100, stalls)

        for filters in ({}, {"search": "模型 author1 trigger", "base_models": ["Base 1", "Base 2"], "sort": "title"},
                        {"tags": ["style"], "folder": "Base 3", "outdated": True, "sort": "size"}):
            times = []
            for _ in range(3):
                start = time.perf_counter()
                found = self.library.query("loras", **filters)
                [self.library.to_card(e) for e in found[:100]]
                times.append(time.perf_counter() - start)
            self.assertTrue(found)
            self.assertLess(min(times), 0.1, filters)


if __name__ == "__main__":
    unittest.main()
