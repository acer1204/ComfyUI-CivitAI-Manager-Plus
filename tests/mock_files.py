"""A local file host with faults, for the download tests.

Like CivitAI it answers the public address with a redirect to a "signed" one. Every signed address
is good for one request, so a client that keeps it instead of asking again gets a 403.
"""

import asyncio
import hashlib
import secrets
import uuid
from dataclasses import dataclass, field

from aiohttp import web

SECRET = "X-Amz-Signature=do-not-leak"


@dataclass
class Served:
    """One file and how the host misbehaves. Change the fields while the test runs."""

    data: bytes
    etag: str | None = '"v1"'
    cuts: list = field(default_factory=list)      # each answer sends that many bytes, then drops the connection
    statuses: list = field(default_factory=list)  # each answer is only this status
    html: bool = False                            # a web page instead of the file
    ranges: bool = True                           # False: Range is ignored, the answer is always 200
    delay: float = 0                              # seconds between two chunks
    chunk: int = 64 * 1024
    gate: asyncio.Event | None = None             # the body waits after the first chunk until this is set
    requests: list = field(default_factory=list)  # (Range header, If-Range header, status, bytes sent)

    @property
    def sha256(self):
        return hashlib.sha256(self.data).hexdigest().upper()


class MockFiles:
    async def __aenter__(self):
        self.files = {}
        self.pictures = {}  # uuid → bytes, or a status
        self.shown = []     # addresses of the pictures that were asked for
        self._signed = {}
        self.active = self.peak = 0
        app = web.Application()
        app.router.add_get("/api/download/models/{name}", self._redirect)
        app.router.add_get("/signed/{name}", self._serve)
        app.router.add_get("/token/{uuid}/{options}/{file}", self._picture)
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=0.1)
        await self._runner.setup()
        for _ in range(2):
            await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        # Two addresses, because a client must treat them differently: CivitAI and its file server.
        self.url, self.file_host = (f"http://127.0.0.1:{port}" for _, port in self._runner.addresses)
        return self

    async def __aexit__(self, *_):
        await self._runner.cleanup()

    def add(self, name, data, **behaviour):
        self.files[name] = Served(data, **behaviour)
        return self.files[name]

    def add_picture(self, data, ext="jpeg"):
        """The address of a picture in the form that CivitAI uses."""
        id = str(uuid.uuid4())
        self.pictures[id] = data
        return f"{self.url}/token/{id}/original=true/{len(self.pictures)}.{ext}"

    def address(self, name):
        return f"{self.url}/api/download/models/{name}"

    async def _redirect(self, request):
        token = secrets.token_hex(8)
        self._signed[token] = request.match_info["name"]
        raise web.HTTPFound(f"{self.file_host}/signed/{request.match_info['name']}?{SECRET}{token}")

    async def _picture(self, request):
        self.shown.append(request.path)
        data = self.pictures[request.match_info["uuid"]]
        return web.Response(status=data) if isinstance(data, int) else web.Response(body=data)

    async def _serve(self, request):
        name = request.match_info["name"]
        if "Authorization" in request.headers:
            return web.Response(status=400, text="only one kind of authorisation is allowed")
        if self._signed.pop(request.query["X-Amz-Signature"].removeprefix("do-not-leak"), None) != name:
            return web.Response(status=403, text="signature used")
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            return await self._answer(request, self.files[name])
        except ConnectionError:  # the client went away
            return web.Response()
        finally:
            self.active -= 1

    async def _answer(self, request, file):
        wanted, condition = request.headers.get("Range"), request.headers.get("If-Range")
        log = [wanted, condition, 200, 0]
        file.requests.append(log)
        if file.statuses:
            log[2] = file.statuses.pop(0)
            return web.Response(status=log[2])
        if file.html:
            return web.Response(text="<html>sign in</html>", content_type="text/html")

        start, headers = 0, {"ETag": file.etag} if file.etag else {}
        if wanted and file.ranges and (condition is None or condition == file.etag):
            start = int(wanted.removeprefix("bytes=").rstrip("-"))
            if start >= len(file.data):
                log[2] = 416
                return web.Response(status=416, headers={"Content-Range": f"bytes */{len(file.data)}"})
            log[2] = 206
            headers["Content-Range"] = f"bytes {start}-{len(file.data) - 1}/{len(file.data)}"

        end = min(len(file.data), start + file.cuts.pop(0)) if file.cuts else len(file.data)
        response = web.StreamResponse(status=log[2], headers=headers)
        response.content_type = "application/octet-stream"
        response.content_length = len(file.data) - start
        await response.prepare(request)
        for at in range(start, end, file.chunk):
            block = file.data[at:min(end, at + file.chunk)]
            await response.write(block)
            log[3] += len(block)
            if file.gate and not file.gate.is_set():
                await file.gate.wait()
            if file.delay:
                await asyncio.sleep(file.delay)
        if end < len(file.data):
            await asyncio.sleep(0.05)  # what the client has not read when the connection breaks is lost
            request.transport.close()
        return response
