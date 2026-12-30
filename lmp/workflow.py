"""Sends LoRAs and prompts to the ComfyUI tab that was used last and waits for its answer."""

import asyncio
import time
import uuid

from .util import LmpError

ACK_TIMEOUT = 3
KEEP_SECONDS = 600
MAX_CLIENTS = 50


class WorkflowLink:
    def __init__(self, env):
        self._env = env
        self._clients = {}    # client id -> None, the last one used is at the end
        self._waiting = {}    # request id -> future of the answer
        self._kept = []       # (time it expires, message) for a tab that did not answer, the oldest first

    def active(self, client_id):
        """A ComfyUI tab was opened or looked at. Returns the messages {"event", "data"} that wait for it, in order."""
        if not isinstance(client_id, str) or not client_id:
            raise LmpError("bad_request", "client_id is missing")
        if client_id not in self._env.clients():  # made up, or gone already
            return []
        self._clients.pop(client_id, None)
        self._clients[client_id] = None
        if len(self._clients) > MAX_CLIENTS:
            del self._clients[next(iter(self._clients))]
        kept, self._kept = self._kept, []
        return [message for expires, message in kept if time.monotonic() < expires]

    async def send(self, event, payload, patient=True):
        """patient=False: a tab that has just not answered. The message waits for it, and nobody for the answer."""
        connected = set(self._env.clients())
        client = next((sid for sid in reversed(self._clients) if sid in connected), None)
        if client is None:
            return _result("no_client", "no_client")
        request_id = uuid.uuid4().hex
        data = {**payload, "request_id": request_id}
        answer = self._waiting[request_id] = asyncio.get_running_loop().create_future()
        try:
            self._env.send(event, data, client)
            return await asyncio.wait_for(answer, ACK_TIMEOUT if patient else 0)
        except asyncio.TimeoutError:
            # Browsers freeze tabs in the background. A prompt takes the place of the one before, LoRAs add up.
            if event == "lmp.prompt":
                self._kept = [item for item in self._kept if item[1]["event"] != event]
            self._kept.append((time.monotonic() + KEEP_SECONDS, {"event": event, "data": data}))
            return _result("waiting", "waiting")
        finally:
            del self._waiting[request_id]

    def ack(self, request_id, data):
        """The answer of lmp.js: {"status": done|choose|failed, "code", "params", "candidates"}. False when it is late."""
        answer = self._waiting.get(request_id)
        if answer is None or answer.done():
            self._kept = [item for item in self._kept if item[1]["data"]["request_id"] != request_id]
            return False
        status = data.get("status")
        answer.set_result(_result(status if status in ("done", "choose") else "failed",
                                  data.get("code"), data.get("params"), data.get("candidates")))
        return True


def _result(status, code, params=None, candidates=None):
    return {"status": status, "code": code, "params": params or {}, "candidates": candidates or []}
