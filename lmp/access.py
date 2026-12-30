"""Who may change things.

With a password only a signed-in browser gets in. Without one, only a browser on this very PC may
change files; everybody else, and everything that came through a proxy, can look but not touch.
"""

import asyncio
import hashlib
import hmac
import ipaddress
import math
import re
import secrets
import time
import unicodedata
from urllib.parse import urlsplit

from .util import LmpError

SESSION_SECONDS = 90 * 24 * 3600
MIN_PASSWORD, MAX_PASSWORD = 6, 200
MAX_TRIES = 5
WAIT_SECONDS = 30

_SCRYPT = {"n": 2 ** 15, "r": 8, "p": 1}
_HOST = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[^\s:/@\[\]]+)(?::\d+)?")
_PROXY_HEADERS = ("forwarded", "x-real-ip", "via")


class Access:
    def __init__(self, settings, db, port):
        self.cookie = f"lmp_session_{port}"  # browsers send a cookie to all ports of an address
        self._settings = settings
        self._db = db
        self._sessions = {}           # sha256(token) -> time it ends
        self._wrong = {}              # address -> (wrong tries, time.monotonic() of the last one)
        self._turn = asyncio.Lock()   # one guess at a time: many at once count like many in a row

    async def start(self):
        """Load the sessions. Without this every browser has to sign in again."""
        self._sessions = await self._db.run(_load_sessions, time.time())

    def end_sessions(self):
        """For Settings.reload(): another ComfyUI has changed the password."""
        self._sessions = {}

    def state(self, request):
        """"full", "login" (password needed first) or "readonly"."""
        if self._settings.access:
            ends = self._sessions.get(_token_hash(request.cookies.get(self.cookie, "")), 0)
            return "full" if ends > time.time() else "login"
        return "full" if _is_local(request) else "readonly"

    async def login(self, password, request):
        """Returns the token for set_cookie()."""
        async with self._turn:
            # Behind a proxy all strangers have the address of this PC. They must not lock out its owner.
            await self._check(password, "this PC" if _is_local(request) else request.remote)
            return await self._new_session()

    async def set_password(self, new, current=None):
        """Set, change or ("") remove the password. Only for a caller in state "full".

        Ends all sessions. Returns a token for the browser that made the change, None without a password.
        """
        if new != "" and not (isinstance(new, str) and MIN_PASSWORD <= len(new) <= MAX_PASSWORD):
            raise LmpError("bad_password", params={"min": MIN_PASSWORD})
        async with self._turn:
            if self._settings.access:
                await self._check(current, None)
            record = None
            if new:
                salt = secrets.token_bytes(16)
                record = {**_SCRYPT, "salt": salt.hex(), "hash": await asyncio.to_thread(_scrypt, new, salt, _SCRYPT)}
            self._sessions = {}
            await self._db.run(_delete_sessions)
            await asyncio.to_thread(self._settings.set_access, record)
            return await self._new_session() if record else None

    async def logout(self, token):
        key = _token_hash(token or "")
        if self._sessions.pop(key, None):
            await self._db.run(_delete_session, key)

    def set_cookie(self, response, request, token):
        proto = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        response.set_cookie(self.cookie, token, max_age=SESSION_SECONDS, path="/", httponly=True, samesite="Strict",
                            secure=request.secure or proto == "https")

    async def _check(self, password, address):
        tries, last = self._wrong.get(address, (0, 0))
        wait = last + WAIT_SECONDS - time.monotonic()
        if tries >= MAX_TRIES and wait > 0:
            raise LmpError("too_many_tries", status=429, params={"seconds": math.ceil(wait)})
        record = self._settings.access
        if not record:
            raise LmpError("no_password", status=409)
        if isinstance(password, str) and len(password) <= MAX_PASSWORD:
            given = await asyncio.to_thread(_scrypt, password, bytes.fromhex(record["salt"]), record)
            # Another ComfyUI may have changed the password meanwhile.
            if hmac.compare_digest(given, record["hash"]) and record == self._settings.access:
                self._wrong.pop(address, None)
                return
        now = time.monotonic()
        self._wrong = {a: (n, t) for a, (n, t) in self._wrong.items() if now - t < WAIT_SECONDS}
        self._wrong[address] = (self._wrong.get(address, (0, 0))[0] + 1, now)
        raise LmpError("wrong_password", status=403)

    async def _new_session(self):
        token = secrets.token_urlsafe(32)
        key, ends = _token_hash(token), time.time() + SESSION_SECONDS
        await self._db.run(_put_session, key, ends)
        self._sessions[key] = ends
        return token


def _is_local(request):
    headers = request.headers
    if any(name.lower().startswith("x-forwarded") or name.lower() in _PROXY_HEADERS for name in headers):
        return False
    hosts, origins = headers.getall("Host", ()), headers.getall("Origin", ())
    host = _HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
    return bool(host) and _is_loopback(host[1]) and all(map(_is_loopback_origin, origins)) \
        and _is_loopback(request.remote or "")


def _is_loopback_origin(origin):
    try:
        return _is_loopback(urlsplit(origin).hostname or "")
    except ValueError:
        return False


def _is_loopback(host):
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


def _scrypt(password, salt, cost):
    # Phones and PCs may type the same text with different code points.
    text = unicodedata.normalize("NFKC", password).encode("utf-8", "surrogatepass")
    return hashlib.scrypt(text, salt=salt, n=cost["n"], r=cost["r"], p=cost["p"], maxmem=2 ** 27, dklen=32).hex()


def _token_hash(token):
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


# ---------------------------------------------------------------- in the database thread

def _load_sessions(conn, now):
    conn.execute("DELETE FROM sessions WHERE expires<=?", (now,))
    return dict(conn.execute("SELECT token_hash, expires FROM sessions"))


def _put_session(conn, key, ends):
    conn.execute("INSERT INTO sessions VALUES(?,?)", (key, ends))


def _delete_session(conn, key):
    conn.execute("DELETE FROM sessions WHERE token_hash=?", (key,))


def _delete_sessions(conn):
    conn.execute("DELETE FROM sessions")
