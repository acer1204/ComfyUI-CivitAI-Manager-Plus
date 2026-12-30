import asyncio
import hashlib
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import helpers

from lmp import hashing
from lmp.db import Database
from lmp.hashing import Hasher, autov1
from lmp.util import LmpError


class AutoV1(unittest.TestCase):
    def test_known_window_and_small_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "模型 #1.safetensors")
            data = os.urandom(1_114_112 + 10)
            with open(path, "wb") as f:
                f.write(data)
            self.assertEqual(autov1(path), hashlib.sha256(data[1_048_576:1_114_112]).hexdigest()[:8])
            os.truncate(path, 1_114_112)
            self.assertIsNotNone(autov1(path))
            os.truncate(path, 1_114_111)
            self.assertIsNone(autov1(path))
            os.truncate(path, 0)
            self.assertIsNone(autov1(path))


class HasherCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # its stack traces take 3/4 of the time
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env = helpers.FakeEnv(folder.name)
        self.db = Database(os.path.join(self.env.data_dir, "lmp.db"))
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.hasher = Hasher(self.db, self.env)
        block = mock.patch.object(hashing, "BLOCK", 1000)
        block.start()
        self.addCleanup(block.stop)

    def file(self, name, data):
        path = os.path.join(self.env.models_dir, "loras", name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    async def test_hash_progress_and_cache(self):
        data = os.urandom(2500)
        path, want = self.file("a 水.safetensors", data), hashlib.sha256(data).hexdigest()
        self.assertIsNone(await self.hasher.cached(path))
        seen, loop_thread = [], threading.get_ident()
        digest = await self.hasher.sha256(path, lambda *p: seen.append((*p, threading.get_ident() == loop_thread)))
        await asyncio.sleep(0)
        self.assertEqual(digest, want)
        self.assertEqual(seen, [(1000, 2500, True), (2000, 2500, True), (2500, 2500, True)])
        with mock.patch.object(self.hasher, "_hash", side_effect=AssertionError("read twice")):
            self.assertEqual(await self.hasher.sha256(path), want)
            self.assertEqual(await Hasher(self.db, self.env).cached(path), want)

    async def test_cache_is_only_valid_for_the_same_file_state(self):
        path = self.file("a.pt", b"one")
        await self.hasher.sha256(path)
        self.file("a.pt", b"longer")
        self.assertIsNone(await self.hasher.cached(path))
        self.assertEqual(await self.hasher.sha256(path), hashlib.sha256(b"longer").hexdigest())
        os.utime(path, ns=(1, 1_000_000_000))
        self.assertIsNone(await self.hasher.cached(path))
        os.unlink(path)
        self.assertIsNone(await self.hasher.cached(path))
        with self.assertRaises(FileNotFoundError):
            await self.hasher.sha256(path)

    async def test_remember_forget_twins(self):
        a, b, c = (self.file(name, b"same") for name in ("a.pt", "b.pt", "c.pt"))
        for path in (a, b):
            await self.hasher.remember(path, "ABC1")
        await self.hasher.remember(c, "other")
        self.assertEqual(await self.hasher.cached_many([a, c, a + "x"]), {a: "abc1", c: "other"})
        self.assertEqual(await self.hasher.twins(a), [os.path.normcase(b)])
        self.assertEqual(await self.hasher.twins(c), [])
        await self.hasher.forget([b])
        self.assertEqual(await self.hasher.twins(a), [])
        self.assertIsNone(await self.hasher.cached(b))

    async def test_one_file_at_a_time_and_same_file_only_once(self):
        paths = [self.file(f"{i}.pt", os.urandom(3000)) for i in range(3)]
        running, most, calls, real = [0], [0], [], self.hasher._hash

        def watched(path, *args):
            running[0] += 1
            most[0] = max(most[0], running[0])
            calls.append(path)
            time.sleep(0.01)
            try:
                return real(path, *args)
            finally:
                running[0] -= 1

        with mock.patch.object(self.hasher, "_hash", watched):
            await asyncio.gather(*(self.hasher.sha256(path) for path in paths * 2))
        self.assertEqual((most[0], sorted(calls)), (1, paths))

    async def test_cancel(self):
        path = self.file("a.pt", os.urandom(5000))
        asked = []
        with self.assertRaises(LmpError) as caught:
            await self.hasher.sha256(path, cancelled=lambda: asked.append(1) or len(asked) == 2)
        self.assertEqual((caught.exception.code, len(asked)), ("cancelled", 2))
        self.assertIsNone(await self.hasher.cached(path))

    async def test_a_caller_that_goes_away_stops_the_reading(self):
        path, blocks = self.file("a.pt", bytes(200_000)), []
        waiting = asyncio.create_task(
            self.hasher.sha256(path, cancelled=lambda: blocks.append(time.sleep(0.01)) and False))
        while not blocks:
            await asyncio.sleep(0.005)
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        await asyncio.sleep(0.05)
        count = len(blocks)
        await asyncio.sleep(0.05)
        self.assertEqual(len(blocks), count)
        self.assertLess(count, 200)

    async def test_the_end_of_the_program_stops_the_reading(self):
        """Nobody sets the event then, but Python waits for the thread."""
        path, blocks = self.file("a.pt", bytes(5000)), []
        ended = asyncio.new_event_loop()
        ended.close()
        with self.assertRaises(LmpError) as caught:
            self.hasher._hash(path, lambda *a: blocks.append(a), None, threading.Event(), ended)
        self.assertEqual((caught.exception.code, len(blocks)), ("cancelled", 1))

    async def test_a_file_that_changes_meanwhile_has_no_hash(self):
        path = self.file("a.pt", bytes(3000))
        with self.assertRaises(LmpError) as caught:
            await self.hasher.sha256(path, cancelled=lambda: os.utime(path, ns=(1, 5_000_000_000)))
        self.assertEqual(caught.exception.code, "file_changed")
        self.assertIsNone(await self.hasher.cached(path))

    async def test_slower_while_generating(self):
        path = self.file("a.pt", bytes(3000))
        self.env.generating = True
        waits, clock = [], iter(range(100))

        class Stop(threading.Event):
            def wait(self, timeout=None):
                waits.append(timeout)

        with mock.patch.object(hashing.time, "monotonic", lambda: next(clock)):
            self.hasher._hash(path, lambda *a: None, None, Stop(), asyncio.get_running_loop())
        self.assertEqual(waits, [3, 3, 3])


if __name__ == "__main__":
    unittest.main()
