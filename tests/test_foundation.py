import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lmp import config, util
from lmp.config import DEFAULTS, Settings
from lmp.db import Database
from lmp.util import LmpError


class Names(unittest.TestCase):
    def test_safe_component(self):
        cases = {
            'a<b>:c"/\\|?*': "a_b__c______", "CON.txt": "_CON.txt", "nul": "_nul", "name. . ": "name",
            "": "_", "  水彩  風 ": "水彩 風", "a\u202eb\x00c": "abc", "...": "_",
            ". .hidden": "hidden",
        }
        for raw, want in cases.items():
            self.assertEqual(util.safe_component(raw), want, raw)
        long = util.safe_component("x" * 300 + ".safetensors", keep_ext=True)
        self.assertEqual(len(long), util.MAX_COMPONENT)
        self.assertTrue(long.endswith(".safetensors"))

    def test_split_folder(self):
        self.assertEqual(util.split_folder("Flux.1 D/作者 A"), ["Flux.1 D", "作者 A"])
        self.assertEqual(util.split_folder(""), [])
        for bad in ("../x", "a/../b", "/abs", "C:/x", "a//b", "a/ b", "a./b", "com1/x", "a\nb", 5):
            with self.assertRaises(LmpError, msg=repr(bad)):
                util.split_folder(bad)


class Files(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = self._tmp.name

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def test_is_inside(self):
        roots = ("D:\\", "D:\\models", "\\\\nas\\loras") if os.name == "nt" else ("/", "/models")
        for root in roots:
            self.assertTrue(util.is_inside(root, root) and util.is_inside(os.path.join(root, "a", "b"), root), root)
        self.assertFalse(util.is_inside(roots[-1] + "2", roots[-1]) or util.is_inside(self.dir, self.path("a")))

    def test_join_inside(self):
        self.assertEqual(util.join_inside(self.dir, ["a", "b"]), self.path("a", "b"))
        with self.assertRaises(LmpError):
            util.join_inside(self.path("sub"), ["..", "x"])

    @unittest.skipUnless(os.name == "nt", "a habit of Windows")
    def test_join_inside_a_folder_that_is_just_being_created(self):
        """realpath then answers with the long form of the name."""
        for prefix, root in (("\\\\?\\", self.dir), ("\\\\?\\UNC\\", "\\\\server\\share")):
            with mock.patch.object(util.os.path, "realpath",
                                   lambda path: path if path == root else prefix + path.removeprefix("\\\\")):
                self.assertEqual(util.join_inside(root, ["a", "b"]), os.path.join(root, "a", "b"))

    def test_join_inside_follows_only_known_links(self):
        os.makedirs(self.path("root"))
        os.makedirs(self.path("elsewhere"))
        try:
            os.symlink(self.path("elsewhere"), self.path("root", "link"), target_is_directory=True)
        except OSError:
            self.skipTest("no permission for links")
        with self.assertRaises(LmpError):
            util.join_inside(self.path("root"), ["link", "x"])
        target = os.path.realpath(self.path("elsewhere"))
        util.join_inside(self.path("root"), ["link", "x"], links=[target])

    def test_rename_never_overwrites(self):
        for name in ("a", "b"):
            Path(self.path(name)).write_text(name)
        with self.assertRaises(LmpError) as caught:
            util.no_overwrite_rename(self.path("a"), self.path("b"))
        self.assertEqual(caught.exception.code, "target_exists")
        self.assertEqual(Path(self.path("b")).read_text(), "b")
        util.no_overwrite_rename(self.path("a"), self.path("A2"))
        self.assertEqual(Path(self.path("A2")).read_text(), "a")
        util.no_overwrite_rename(self.path("A2"), self.path("a2"))
        self.assertEqual(sorted(os.listdir(self.dir)), ["a2", "b"])

    @unittest.skipIf(os.name == "nt", "Windows renames without links")
    def test_rename_through_links(self):
        source, target = self.path("a"), self.path("b")
        Path(source).write_text("a")
        os.link(source, target)
        with self.assertRaises(LmpError) as caught:
            util.no_overwrite_rename(source, target)
        self.assertEqual(caught.exception.code, "target_exists")
        os.unlink(target)
        with mock.patch.object(util.os, "unlink", side_effect=[PermissionError(1, "no"), None]) as unlink, \
                self.assertRaises(PermissionError):
            util.no_overwrite_rename(source, target)
        self.assertEqual([call.args[0] for call in unlink.call_args_list], [source, target])

    @unittest.skipIf(os.name == "nt", "file modes")
    def test_new_files_are_private_only_on_demand(self):
        util.write_json_atomic(self.path("a"), {})
        util.write_json_atomic(self.path("b"), {}, private=True)
        modes = [os.stat(self.path(name)).st_mode & 0o777 for name in ("a", "b")]
        self.assertEqual(modes, [0o666 & ~util._UMASK, 0o600])

    def test_json(self):
        path = self.path("x.json")
        util.write_json_atomic(path, {"名": 1})
        self.assertEqual(util.read_json(path), {"名": 1})
        Path(path).write_text("{oops")
        self.assertEqual(util.read_json(path, {}, quarantine=True), {})
        self.assertFalse(os.path.exists(path))
        self.assertEqual(len([n for n in os.listdir(self.dir) if "corrupt" in n]), 1)
        Path(path).write_text("[" * 100_000)
        self.assertEqual(util.read_json(path, "damaged"), "damaged")

    def test_half_an_emoji_can_be_stored(self):
        """Other programs cut texts and file names in the middle of one."""
        path = self.path("x.json")
        util.write_json_atomic(path, {"圖": "cut \ud83d"})
        self.assertEqual(util.read_json(path), {"圖": "cut \ud83d"})
        self.assertEqual(util.json_text({"圖": "🎨"}), '{"圖": "🎨"}')
        for text in (util.json_text(["cut \ud83d"]), util.path_key(self.path("cut \ud83d.pt"))):
            self.assertEqual(sqlite3.connect(":memory:").execute("SELECT ?", (text,)).fetchone(), (text,))
        self.assertEqual(util.path_key(self.path("水彩 🎨.pt")), os.path.normcase(self.path("水彩 🎨.pt")))

    def test_the_data_is_on_the_disk_before_the_new_name(self):
        steps = []
        with mock.patch.object(util.os, "fsync", lambda fd: steps.append(("fsync", os.fstat(fd).st_size))), \
                mock.patch.object(util.os, "replace", lambda src, dst: steps.append(("replace", os.path.basename(dst)))):
            util.write_bytes_atomic(self.path("a"), b"12345")
        self.assertEqual(steps, [("fsync", 5), ("replace", "a")])

    def test_instance_lock(self):
        first, second = util.InstanceLock(self.path("l")), util.InstanceLock(self.path("l"))
        self.assertTrue(first.acquire())
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_settings(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = Settings(self.dir)
            self.assertEqual(settings.public()["path_template"], DEFAULTS["path_template"])
            settings.update({"max_concurrent": 99, "civitai_api_key": " k ", "unknown": 1})
            settings.set_access({"hash": "h"})
            again = Settings(self.dir)
            self.assertEqual(again.get("max_concurrent"), 5)
            self.assertEqual(again.api_key(), ("k", "settings"))
            self.assertEqual(again.access, {"hash": "h"})
            self.assertNotIn("civitai_api_key", again.public())
            self.assertNotIn("access", again.public())
            for bad in ({"proxy": "ftp://x"}, {"path_template": "../x"}, {"path_template": "{nope}"},
                        {"nsfw_mode": "x"}, {"page_size": True}, {"civitai_api_key": "a b"}):
                with self.assertRaises(LmpError, msg=str(bad)):
                    again.update(bad)
            again.update({"path_template": ""})
            again.update({"civitai_api_key": ""})
        with mock.patch.dict(os.environ, {"CIVITAI_API_TOKEN": "e"}, clear=True):
            self.assertEqual(again.api_key(), ("e", "env"))

    def test_default_rule_of_the_first_version(self):
        """That version kept every default with the first setting that was changed."""
        by_author, path = "{base_model}/{author}", self.path("settings.json")
        for saved, expected in (({"path_template": by_author, "page_size": 20}, DEFAULTS["path_template"]),
                                ({"path_template": "{author}", "page_size": 20}, "{author}"),
                                ({"path_template": "", "page_size": 20}, "")):
            util.write_json_atomic(path, saved)
            settings = Settings(self.dir)
            self.assertEqual((settings.get("path_template"), settings.get("page_size")), (expected, 20))
        settings.update({"path_template": by_author})  # now somebody has chosen it
        self.assertEqual(Settings(self.dir).get("path_template"), by_author)

    def test_a_setting_and_the_password_at_the_same_time(self):
        settings, real = Settings(self.dir), config.write_json_atomic

        def slow(*args, **options):
            time.sleep(0.05)
            real(*args, **options)

        with mock.patch.object(config, "write_json_atomic", slow):
            jobs = [threading.Thread(target=settings.update, args=({"max_concurrent": 4},)),
                    threading.Thread(target=settings.set_access, args=({"hash": "h"},))]
            for job in jobs:
                job.start()
            for job in jobs:
                job.join()
        stored = Settings(self.dir)
        self.assertEqual((stored.get("max_concurrent"), stored.access), (4, {"hash": "h"}))

    def test_settings_of_another_comfyui(self):
        first, second = Settings(self.dir), Settings(self.dir)
        self.assertFalse(second.reload())
        first.update({"nsfw_mode": "blur"})
        self.assertFalse(second.reload())
        self.assertEqual(second.get("nsfw_mode"), "blur")
        for access in ({"hash": "h"}, {"hash": "i"}, None):
            first.set_access(access)
            self.assertTrue(second.reload())
            self.assertEqual(second.access, access)
            self.assertFalse(second.reload())
        first.set_access({"hash": "h"})
        with mock.patch.object(config, "read_json", side_effect=PermissionError(13, "being replaced")):
            self.assertFalse(second.reload())
        self.assertTrue(second.reload())
        Path(self.path("settings.json")).write_text("{oops")  # damaged: what is known stays
        self.assertFalse(second.reload())
        self.assertEqual((second.access, second.get("nsfw_mode")), ({"hash": "h"}, "blur"))


class Media(unittest.TestCase):
    def test_sniff(self):
        self.assertEqual(util.sniff_media(b"\x89PNG\r\n\x1a\n" + b"0" * 20), "png")
        self.assertEqual(util.sniff_media(b"RIFF1234WEBPVP8 "), "webp")
        self.assertEqual(util.sniff_media(b"\0\0\0\x20ftypisom0000"), "mp4")
        self.assertIsNone(util.sniff_media(b"<svg xmlns="))
        self.assertIsNone(util.sniff_media(b""))


class Db(unittest.IsolatedAsyncioTestCase):
    async def test_transactions_and_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "lmp.db")
            db = Database(path)
            await db.open()
            put = lambda c, k, v: c.execute("INSERT INTO kv VALUES(?,?)", (k, v)) and None
            await db.run(put, "a", "1")

            def broken(conn):
                put(conn, "b", "2")
                raise ValueError("stop")

            with self.assertRaises(ValueError):
                await db.run(broken)
            db.run_nowait(put, "c", "3")
            rows = await db.run(lambda c: c.execute("SELECT key FROM kv ORDER BY key").fetchall())
            self.assertEqual(rows, [("a",), ("c",)])
            await db.close()

            for suffix in ("-wal", "-shm"):
                if os.path.exists(path + suffix):
                    os.unlink(path + suffix)
            Path(path).write_bytes(b"this is no database" * 100)
            db = Database(path)
            await db.open()
            rows = await db.run(lambda c: c.execute("SELECT * FROM kv").fetchall())
            self.assertEqual(rows, [])
            await db.close()
            self.assertTrue(any("corrupt" in n for n in os.listdir(folder)))

    async def test_lock_table(self):
        locks, order = util.LockTable(), []

        async def job(name, *paths):
            async with locks.hold(*paths):
                order.append(name + "+")
                await asyncio.sleep(0.01)
                order.append(name + "-")

        await asyncio.gather(job("1", "a", "b"), job("2", "b", "a"), job("3", "a"))
        self.assertEqual([o[0] for o in order[::2]], [o[0] for o in order[1::2]])
        order.clear()  # both have the same sidecar and cover
        await asyncio.gather(job("1", "a.b.safetensors"), job("2", "a.b.ckpt"))
        self.assertEqual([o[0] for o in order], ["1", "1", "2", "2"])
        order.clear()
        await asyncio.gather(job("1", "a.b.pt"), job("2", "a.c.pt"))
        self.assertEqual([o[0] for o in order], ["1", "2", "1", "2"])


if __name__ == "__main__":
    unittest.main()
