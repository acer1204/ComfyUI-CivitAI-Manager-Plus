import asyncio
import tempfile
import unittest
from unittest import mock

from helpers import FakeEnv
from lmp import workflow
from lmp.util import LmpError
from lmp.workflow import WorkflowLink


class Link(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env = FakeEnv(folder.name)
        self.env.client_ids = ["a", "b"]
        self.link = WorkflowLink(self.env)

    async def start(self, payload=None):
        """Send without an answer yet. Returns the running send and the data the tab received."""
        task = asyncio.create_task(self.link.send("lmp.loras", payload or {"mode": "append"}))
        await asyncio.sleep(0)
        return task, self.env.sent[-1][1]

    async def unanswered(self, payload=None):
        with mock.patch.object(workflow, "ACK_TIMEOUT", 0.01):
            task, data = await self.start(payload)
            return await task, data

    async def test_last_used_tab_gets_it(self):
        for client in ("a", "b", "a"):
            self.assertEqual(self.link.active(client), [])
        task, data = await self.start({"mode": "append", "entries": []})
        self.assertEqual(self.env.sent, [("lmp.loras", {"mode": "append", "entries": [], "request_id": data["request_id"]}, "a")])
        self.assertTrue(self.link.ack(
            data["request_id"], {"status": "done", "code": "loras_added", "params": {"count": 1}, "extra": 1}))
        self.assertEqual(await task, {"status": "done", "code": "loras_added", "params": {"count": 1}, "candidates": []})

    async def test_closed_tab_is_skipped(self):
        self.link.active("a")
        self.link.active("b")
        self.env.client_ids = ["a"]
        task, data = await self.start()
        self.assertEqual(self.env.sent[-1][2], "a")
        self.link.ack(data["request_id"], {"status": "choose", "code": "choose_node", "candidates": [{"node_id": "1", "title": "x"}]})
        self.assertEqual((await task)["candidates"], [{"node_id": "1", "title": "x"}])

    async def test_no_client(self):
        self.assertEqual((await self.link.send("lmp.loras", {}))["status"], "no_client")   # nobody reported yet
        self.link.active("gone")
        self.assertEqual((await self.link.send("lmp.loras", {}))["status"], "no_client")
        self.assertEqual(self.env.sent, [])
        self.assertEqual(self.link.active("a"), [])

    async def test_unknown_status_is_a_failure(self):
        self.link.active("a")
        task, data = await self.start()
        self.link.ack(data["request_id"], {"status": "waiting", "code": "x"})
        self.assertEqual((await task)["status"], "failed")

    async def test_unanswered_messages_are_kept_once_in_their_order(self):
        self.link.active("a")
        kept = []
        for number in range(3):
            result, data = await self.unanswered({"n": number})
            self.assertEqual(result["status"], "waiting")
            kept.append({"event": "lmp.loras", "data": data})
        self.assertEqual(self.link.active("b"), kept)
        self.assertEqual(self.link.active("a"), [])

    async def test_only_the_newest_prompt_is_kept(self):
        self.link.active("a")
        loras = await self.unanswered()
        for prompt in ("old", "new"):
            answer = await self.link.send("lmp.prompt", {"prompt": prompt}, patient=False)
            self.assertEqual(answer["status"], "waiting")
        first, second = self.link.active("a")
        self.assertEqual((first["data"], second["event"], second["data"]["prompt"]), (loras[1], "lmp.prompt", "new"))

    async def test_late_answer_drops_the_kept_message(self):
        self.link.active("a")
        _, data = await self.unanswered()
        _, other = await self.unanswered()
        self.assertFalse(self.link.ack("other", {"status": "done"}))
        self.assertFalse(self.link.ack(data["request_id"], {"status": "done"}))
        self.assertEqual([message["data"] for message in self.link.active("a")], [other])

    async def test_kept_message_expires(self):
        self.link.active("a")
        await self.unanswered()
        with mock.patch.object(workflow.time, "monotonic", return_value=workflow.time.monotonic() + workflow.KEEP_SECONDS + 1):
            self.assertEqual(self.link.active("a"), [])

    async def test_client_list_is_bounded(self):
        self.env.client_ids = [f"client {n}" for n in range(200)]
        for client in self.env.client_ids:
            self.link.active(client)
        self.assertEqual(len(self.link._clients), workflow.MAX_CLIENTS)
        for bad in (None, "", 5):
            with self.assertRaises(LmpError):
                self.link.active(bad)


if __name__ == "__main__":
    unittest.main()
