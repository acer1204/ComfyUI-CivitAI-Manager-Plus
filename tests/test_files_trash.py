import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import helpers  # noqa: F401  (puts the project on sys.path)

from lmp import trash
from lmp.util import LmpError

WINDOWS = os.name == "nt"


class Folder(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = os.path.realpath(folder.name)

    def file(self, *parts, data=b"x"):
        path = os.path.join(self.folder, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    async def refused(self, code, *paths):
        with self.assertRaises(LmpError) as caught:
            await trash.to_trash(paths)
        self.assertEqual(caught.exception.code, code)


@unittest.skipUnless(WINDOWS, "Windows recycle bin")
class WindowsBin(Folder):
    async def test_one_real_file_goes_to_the_bin(self):
        path = self.file("lmp test 水彩 #1 [50%] it's.txt", data=b"lora manager plus test file")
        if not trash.can_recycle(path):
            self.skipTest("no recycle bin on the drive of the temp folder")
        await trash.to_trash([path])
        self.assertEqual(os.listdir(self.folder), [])

    async def test_a_file_in_use_stays(self):
        path = self.file("a.txt")
        with open(path, "rb"):
            await self.refused("file_in_use", path)
        self.assertTrue(os.path.exists(path))

    async def test_nothing_is_touched_when_one_cannot_go(self):
        first, second = self.file("a.txt"), self.file("b.txt")
        with mock.patch.object(trash, "_shell_delete") as shell, \
                mock.patch.object(trash, "can_recycle", lambda path: path == first):
            await self.refused("trash_unavailable", first, second)
        shell.assert_not_called()

    async def test_the_shell_says_yes_but_the_file_is_there(self):
        with mock.patch.object(trash, "_shell_delete", return_value=0):
            await self.refused("trash_failed", self.file("a.txt"))

    async def test_many_go_in_order_and_stop_at_the_first_in_use(self):
        paths = [self.file(name) for name in ("a.txt", "b.txt", "c.txt")]
        if not trash.can_recycle(paths[0]):
            self.skipTest("no recycle bin on the drive of the temp folder")
        with open(paths[1], "rb"):
            await self.refused("file_in_use", *paths)
        self.assertEqual(os.listdir(self.folder), ["b.txt", "c.txt"])

    def test_where_the_bin_does_not_work(self):
        path = self.file("a.txt", data=bytes(1000))
        self.assertTrue(trash.can_recycle(path))
        self.assertFalse(trash.can_recycle(os.path.join(self.folder, "missing.txt")))
        self.assertFalse(trash.can_recycle(r"\\server\share\a.txt"))
        with mock.patch.object(trash, "_DRIVE_FIXED", 99):  # the drive is of another type
            self.assertFalse(trash.can_recycle(path))
        with mock.patch.object(trash, "_MAX_PATH", len(path)):
            self.assertFalse(trash.can_recycle(path))
        with mock.patch.object(trash, "_bin_limit", return_value=1001) as asked:
            bins = {}
            self.assertTrue(trash.can_recycle(path, bins) and trash.can_recycle(path, bins))
            asked.assert_called_once()
        for limit, want in ((0, False), (1000, False), (1001, True)):
            with mock.patch.object(trash, "_bin_limit", return_value=limit):
                self.assertEqual(trash.can_recycle(path), want, limit)

    def test_a_folder_counts_with_all_its_files(self):
        self.file("examples", "1.png", data=bytes(600))
        self.file("examples", "thumbs", "1.webp", data=bytes(400))
        for limit, want in ((1000, False), (1001, True)):
            with mock.patch.object(trash, "_bin_limit", return_value=limit):
                self.assertEqual(trash.can_recycle(os.path.join(self.folder, "examples")), want)

    def test_a_folder_with_a_path_that_is_too_long(self):
        """The shell then destroys the whole folder and says that all is well."""
        folder = os.path.join(self.folder, "examples")
        longest = len(self.file("examples", "thumbs", "a long name.webp"))
        for limit, want in ((longest, False), (longest + 1, True)):
            with mock.patch.object(trash, "_MAX_PATH", limit), mock.patch.object(trash, "_bin_accepts", lambda *_: True):
                self.assertEqual(trash.can_recycle(folder), want, limit)
        os.makedirs(os.path.join(folder, "an empty folder with an even longer name"))
        with mock.patch.object(trash, "_MAX_PATH", longest + 1), mock.patch.object(trash, "_bin_accepts", lambda *_: True):
            self.assertFalse(trash.can_recycle(folder))

    def test_limit_comes_from_the_settings_of_the_volume(self):
        settings = {}
        with mock.patch.object(trash, "_registry", lambda hive, key, name: settings.get(name)):
            default = trash._bin_limit("{x}", self.folder)
            self.assertGreater(default, 0)
            settings["MaxCapacity"] = 5
            self.assertEqual(trash._bin_limit("{x}", self.folder), 5 * 1024 * 1024)
            for name in ("NukeOnDelete", "NoRecycleFiles"):
                settings[name] = 1
                self.assertEqual(trash._bin_limit("{x}", self.folder), 0)
                del settings[name]

    def test_a_folder_link_is_judged_by_its_real_place(self):
        import _winapi
        path = self.file("real", "a.txt")
        _winapi.CreateJunction(os.path.dirname(path), os.path.join(self.folder, "link"))
        self.assertEqual(trash.real_location(os.path.join(self.folder, "link", "a.txt")), path)


class OtherSystems(Folder):
    async def test_send2trash(self):
        path = self.file("a.txt")
        module = types.ModuleType("send2trash")
        module.send2trash = os.unlink
        with mock.patch.object(trash.os, "name", "posix"), mock.patch.dict(sys.modules, send2trash=module):
            self.assertTrue(trash.can_recycle(path))
            await trash.to_trash([path])
            self.assertFalse(os.path.exists(path))

            module.send2trash = mock.Mock(side_effect=PermissionError(13, "no"))
            await self.refused("trash_failed", self.file("b.txt"))
        with mock.patch.object(trash.os, "name", "posix"), mock.patch.dict(sys.modules, send2trash=None):
            await self.refused("trash_unavailable", self.file("b.txt"))


if __name__ == "__main__":
    unittest.main()
