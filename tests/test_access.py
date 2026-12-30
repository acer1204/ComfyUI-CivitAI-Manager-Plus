import asyncio
import itertools
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import helpers  # noqa: F401  (puts the project on sys.path)
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from multidict import CIMultiDict

from lmp import access as access_module
from lmp.access import Access
from lmp.config import Settings
from lmp.db import Database
from lmp.util import LmpError


def request(host="127.0.0.1:8188", remote="127.0.0.1", token=None, **headers):
    fields = [(name.replace("_", "-"), value) for name, value in headers.items()]
    if host is not None:
        fields.append(("Host", host))
    if token:
        fields.append(("Cookie", f"lmp_session_8188={token}"))
    transport = mock.Mock()
    transport.get_extra_info = lambda key, default=None: (remote, 50000) if key == "peername" else default
    return make_mocked_request("GET", "/", headers=CIMultiDict(fields), transport=transport)


class AccessCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)  # its stack traces take 3/4 of the time
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.db = Database(os.path.join(self.folder, "lmp.db"))
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        self.settings = Settings(self.folder)
        self.access = Access(self.settings, self.db, 8188)
        await self.access.start()
        cheap = mock.patch.dict(access_module._SCRYPT, {"n": 16, "p": 1})
        cheap.start()
        self.addCleanup(cheap.stop)

    async def refused(self, code, work):
        with self.assertRaises(LmpError) as caught:
            await work
        self.assertEqual(caught.exception.code, code)
        return caught.exception


class WithoutPassword(AccessCase):
    async def test_only_a_browser_on_this_pc_is_full(self):
        full = [
            {}, {"host": "localhost:8188"}, {"host": "LOCALHOST"}, {"host": "[::1]:8188", "remote": "::1"},
            {"host": "127.0.0.1", "remote": "::ffff:127.0.0.1"}, {"Origin": "http://127.0.0.1:8188"},
            {"Origin": "http://localhost:8188"}, {"Origin": "http://[::1]:8188"},
        ]
        readonly = [
            {"host": "192.168.1.5:8188"}, {"host": "pc.example.com"}, {"host": "0.0.0.0:8188"}, {"host": None},
            {"host": ""}, {"host": "127.0.0.1.evil.com"}, {"host": "evil.com:127"}, {"host": "x@127.0.0.1"},
            {"host": "[::1"}, {"host": "localhost.evil.com"}, {"host": "[::ffff:192.168.1.5]"},
            {"remote": "192.168.1.9"}, {"remote": ""}, {"remote": "::ffff:192.168.1.9"},
            {"Origin": "https://evil.com"}, {"Origin": "null"}, {"Origin": "http://127.0.0.1.evil.com"},
            {"Origin": "http://localhost@evil.com"}, {"Origin": "http://[bad"}, {"Origin": "file://"},
        ]
        for name in ("X-Forwarded-For", "x-forwarded-host", "X-Forwarded-Proto", "X-Forwarded-Anything",
                     "Forwarded", "X-Real-IP", "x-real-ip", "Via"):
            readonly.append({name: "127.0.0.1"})
        for case in full:
            self.assertEqual(self.access.state(request(**case)), "full", case)
        for case in readonly:
            self.assertEqual(self.access.state(request(**case)), "readonly", case)

    async def test_every_condition_is_needed(self):
        bad = {"host": "10.0.0.2:8188", "remote": "10.0.0.3", "Origin": "http://10.0.0.2:8188", "Via": "1.1 proxy"}
        for count in range(1, len(bad) + 1):
            for names in itertools.combinations(bad, count):
                self.assertEqual(self.access.state(request(**{n: bad[n] for n in names})), "readonly", names)

    async def test_two_host_headers(self):
        both = make_mocked_request("GET", "/", headers=CIMultiDict([("Host", "127.0.0.1"), ("Host", "evil.com")]))
        self.assertEqual(self.access.state(both), "readonly")

    async def test_login_needs_a_password(self):
        await self.refused("no_password", self.access.login("anything", request()))


class WithPassword(AccessCase):
    async def test_cookie_is_needed_everywhere(self):
        token = await self.access.set_password("密碼 abc")
        for case in ({}, {"host": "models.example.com", "X_Forwarded_For": "8.8.8.8", "remote": "10.0.0.1"}):
            self.assertEqual(self.access.state(request(**case)), "login")
            self.assertEqual(self.access.state(request(token="wrong", **case)), "login")
            self.assertEqual(self.access.state(request(token=token, **case)), "full")

    async def test_nothing_secret_is_stored(self):
        token = await self.access.set_password("secret-word")
        await self.db.close()
        for name in os.listdir(self.folder):
            with open(os.path.join(self.folder, name), "rb") as f:
                data = f.read()
            self.assertNotIn(b"secret-word", data, name)
            self.assertNotIn(token.encode(), data, name)
        self.assertNotIn("access", self.settings.public())

    async def test_sessions_survive_a_restart_until_they_end(self):
        token = await self.access.set_password("secret-word")
        again = Access(Settings(self.folder), self.db, 8188)
        self.assertEqual(again.state(request(token=token)), "login")
        await again.start()
        self.assertEqual(again.state(request(token=token)), "full")
        later = SimpleNamespace(time=lambda: time.time() + 91 * 24 * 3600)
        with mock.patch.object(access_module, "time", later):
            self.assertEqual(again.state(request(token=token)), "login")
            await again.start()
            self.assertEqual(await self.db.run(lambda c: c.execute("SELECT count(*) FROM sessions").fetchone()[0]), 0)

    async def test_login_and_logout(self):
        await self.access.set_password("ｓｅｃｒｅｔ1")  # full-width letters of an input method
        await self.refused("wrong_password", self.access.login("secret2", request()))
        await self.refused("wrong_password", self.access.login(None, request()))
        await self.refused("wrong_password", self.access.login("x" * 100_000, request()))
        first = await self.access.login("secret1", request())
        second = await self.access.login("secret1", request())
        self.assertNotEqual(first, second)
        await self.access.logout(first)
        await self.access.logout(None)
        self.assertEqual(self.access.state(request(token=first)), "login")
        self.assertEqual(self.access.state(request(token=second)), "full")

    async def test_a_change_ends_all_sessions(self):
        first = await self.access.set_password("secret1")
        other = await self.access.login("secret1", request())
        await self.refused("wrong_password", self.access.set_password("secret2", "nope"))
        await self.refused("wrong_password", self.access.set_password("secret2"))
        await self.refused("bad_password", self.access.set_password("short", "secret1"))
        await self.refused("bad_password", self.access.set_password(None, "secret1"))
        self.assertEqual(self.access.state(request(token=other)), "full")
        new = await self.access.set_password("secret2", "secret1")
        self.assertEqual([self.access.state(request(token=t)) for t in (first, other, new)], ["login", "login", "full"])
        await self.refused("wrong_password", self.access.login("secret1", request()))

    async def test_remove_the_password(self):
        token = await self.access.set_password("secret1")
        self.assertIsNone(await self.access.set_password("", "secret1"))
        self.assertIsNone(Settings(self.folder).access)
        self.assertEqual(self.access.state(request(token=token)), "full")
        self.assertEqual(self.access.state(request(host="192.168.1.5", token=token)), "readonly")

    async def test_five_wrong_tries_then_a_wait(self):
        await self.access.set_password("secret1")
        now = SimpleNamespace(value=1000.0)
        clock = mock.patch.object(access_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: now.value))
        clock.start()
        self.addCleanup(clock.stop)
        # All at once: counted one by one, and only five guesses are looked at.
        tries = await asyncio.gather(*(self.access.login("wrong", request()) for _ in range(20)),
                                     return_exceptions=True)
        self.assertEqual([e.code for e in tries], ["wrong_password"] * 5 + ["too_many_tries"] * 15)
        error = await self.refused("too_many_tries", self.access.login("secret1", request()))
        self.assertEqual((error.status, error.params["seconds"]), (429, 30))
        self.assertTrue(await self.access.login("secret1", request(remote="10.0.0.7")))  # somebody else
        # Through a proxy everybody has the address of this PC.
        self.assertTrue(await self.access.login("secret1", request(X_Forwarded_For="8.8.8.8")))
        now.value += 29
        await self.refused("too_many_tries", self.access.login("secret1", request()))
        now.value += 2
        await self.refused("wrong_password", self.access.login("wrong", request()))
        self.assertTrue(await self.access.login("secret1", request()))

    async def test_strangers_behind_a_proxy_do_not_lock_out_this_pc(self):
        await self.access.set_password("secret1")
        for _ in range(5):
            await self.refused("wrong_password", self.access.login("guess", request(X_Forwarded_For="6.6.6.6")))
        # They cannot go on with an address they made up.
        await self.refused("too_many_tries", self.access.login("guess", request(X_Forwarded_For="7.7.7.7")))
        self.assertTrue(await self.access.login("secret1", request()))

    async def test_a_password_changed_by_another_comfyui(self):
        token = await self.access.set_password("secret1")
        other = Access(Settings(self.folder), self.db, 8188)
        await other.start()
        self.assertEqual(other.state(request(token=token)), "full")
        other.end_sessions()
        self.assertEqual(other.state(request(token=token)), "login")

        def scrypt(*args, real=access_module._scrypt):
            self.settings.set_access({**self.settings.access, "hash": "00" * 32})  # at the same moment
            return real(*args)

        with mock.patch.object(access_module, "_scrypt", scrypt):
            await self.refused("wrong_password", self.access.login("secret1", request()))

    async def test_two_ports_do_not_disturb_each_other(self):
        """A browser has one set of cookies for all ports of an address."""
        await self.access.set_password("secret1")
        other, response = Access(self.settings, self.db, 8189), web.Response()
        for access in (self.access, other):
            access.set_cookie(response, request(), await access.login("secret1", request()))
        cookies = "; ".join(f"{name}={morsel.value}" for name, morsel in response.cookies.items())
        for access in (self.access, other):
            self.assertEqual(access.state(request(Cookie=cookies)), "full")

    async def test_cookie(self):
        def cookie(**case):
            response = web.Response()
            self.access.set_cookie(response, request(**case), "token")
            return response.cookies["lmp_session_8188"].OutputString()

        text = cookie()
        for part in ("lmp_session_8188=token", "HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={90 * 24 * 3600}"):
            self.assertIn(part, text)
        self.assertNotIn("Secure", text)
        self.assertIn("Secure", cookie(X_Forwarded_Proto="https"))
        self.assertIn("Secure", cookie(X_Forwarded_Proto="https, http"))
        self.assertNotIn("Secure", cookie(X_Forwarded_Proto="http"))


if __name__ == "__main__":
    unittest.main()
