"""The whole folder loaded the way ComfyUI loads a custom node, with stand-ins for ComfyUI's own modules."""

import asyncio
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import helpers
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lmp.util import InstanceLock


class FakeServer:
    """The members of PromptServer that the manager uses."""

    def __init__(self):
        self.routes = web.RouteTableDef()
        self.app = web.Application()
        self.sockets = {}
        self.prompt_queue = types.SimpleNamespace(currently_running={})
        self.sent = []

    def send_sync(self, event, data, sid=None):
        self.sent.append((event, data, sid))

    def add_routes(self):
        copies = web.RouteTableDef()
        for route in self.routes:
            copies.route(route.method, "/api" + route.path)(route.handler, **route.kwargs)
        self.app.add_routes(copies)
        self.app.add_routes(self.routes)


def stand_ins(base):
    """(server, {name: module}) of a ComfyUI whose models are in <base>/models."""
    server = FakeServer()
    loras = os.path.join(base, "models", "loras")
    extensions = {".ckpt", ".pt", ".pt2", ".bin", ".pth", ".safetensors", ".pkl", ".sft"}
    names = ("comfy", "comfy.sd", "comfy.utils", "comfy.cli_args", "folder_paths", "server")
    modules = {name: types.ModuleType(name) for name in names}
    modules["comfy"].sd, modules["comfy"].utils = modules["comfy.sd"], modules["comfy.utils"]
    modules["comfy.cli_args"].args = types.SimpleNamespace(disable_api_nodes=True, port=8188)
    modules["comfy.utils"].load_torch_file = modules["comfy.sd"].load_lora_for_models = lambda: None
    modules["server"].PromptServer = types.SimpleNamespace(instance=server)
    paths = modules["folder_paths"]
    paths.models_dir = os.path.join(base, "models")
    paths.folder_names_and_paths = {
        "custom_nodes": ([base], set()),
        "loras": ([loras, loras + os.sep, os.path.join(base, "models", "x", "..", "loras")], extensions),
        "vae": ([os.path.join(base, "models", "vae")], extensions),
        "LLM": ([base], set()),
    }
    paths.filename_list_cache = {"loras": ([], {}, 0.0)}
    paths.get_folder_paths = lambda name: paths.folder_names_and_paths[name][0][:]
    paths.get_user_directory = lambda: os.path.join(base, "user")
    return server, modules


def load_package():
    """nodes.load_custom_node of ComfyUI: the path is the name of the module, and it has dashes."""
    name = helpers.PROJECT.replace(".", "_x_")
    spec = importlib.util.spec_from_file_location(name, os.path.join(helpers.PROJECT, "__init__.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class Package(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.base = os.path.realpath(folder.name)
        self.loras = os.path.join(self.base, "models", "loras")
        helpers.make_model(os.path.join(self.loras, "a.safetensors"))
        self.server, modules = stand_ins(self.base)
        self.paths = modules["folder_paths"]
        patch = mock.patch.dict(sys.modules, modules)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_everything_works_from_there(self):
        module = load_package()
        self.assertEqual(set(module.NODE_CLASS_MAPPINGS), set(module.NODE_DISPLAY_NAME_MAPPINGS))
        self.assertTrue(os.path.isfile(os.path.join(helpers.PROJECT, module.WEB_DIRECTORY, "lmp.js")))
        self.server.add_routes()
        async with TestClient(TestServer(self.server.app)) as client:
            async def get(path):
                async with client.get(path) as response:
                    return await response.json()

            config = await get("/api/lmp/config")
            self.assertEqual([category["key"] for category in config["categories"]], ["loras", "vae"])
            self.assertEqual([root["path"] for root in config["categories"][0]["roots"]], [self.loras])
            self.assertTrue(config["external_media_blocked"])
            self.server.port = 9001
            self.assertEqual((await get("/lmp/config"))["port"], 9001)
            async with client.get("/loras-plus") as response:
                self.assertEqual(response.status, 200)
            while (listed := await get("/lmp/models?category=loras"))["scanning"]:
                await asyncio.sleep(0.02)
            self.assertEqual([card["name"] for card in listed["items"]], ["a"])

            services = next(handler for handler in self.server.app.on_startup if handler.__name__ == "start") \
                .__closure__[0].cell_contents
            env = services.env
            self.assertEqual(env.data_dir, os.path.join(self.base, "user", "__lora_manager_plus"))
            self.assertTrue(os.path.isfile(os.path.join(env.data_dir, "lmp.db")))
            self.assertNotIn(".pkl", env.extensions("loras"))
            self.assertIn(".gguf", env.extensions("loras"))
            env.invalidate("loras")
            env.invalidate("vae")
            self.assertEqual(self.paths.filename_list_cache, {})
            self.assertFalse(env.is_generating())
            self.server.prompt_queue.currently_running[0] = object()
            self.server.sockets["tab"] = object()
            self.assertTrue(env.is_generating())
            self.assertEqual(env.clients(), ["tab"])
            env.send("e", {"a": 1}, "tab")
            self.assertEqual(self.server.sent, [("e", {"a": 1}, "tab")])
            self.paths.folder_names_and_paths["loras"][0].append(self.base)
            self.assertEqual(env.roots("loras"), [self.loras, self.base])
            await services.close()

    async def test_installed_twice(self):
        load_package()
        with self.assertLogs("lora_manager_plus", "ERROR") as logs:
            self.assertTrue(load_package().NODE_CLASS_MAPPINGS)
        self.assertIn("installed twice", logs.output[0])
        self.assertEqual([route.path for route in self.server.routes].count("/loras-plus"), 1)
        start, = [handler for handler in self.server.app.on_startup if handler.__name__ == "start"]
        services = start.__closure__[0].cell_contents

        # Version 0.1.0 adds its page all the same, and then wants the data folder.
        self.server.routes.get("/loras-plus")(lambda request: None)
        with self.assertLogs("lora_manager_plus", "ERROR") as logs:
            await start(self.server.app)
        self.assertIn("installed twice", logs.output[0])
        self.assertFalse(InstanceLock(os.path.join(services.env.data_dir, "lmp.lock")).acquire())
        await services.ready()
        self.assertTrue(services.owner)
        await services.close()

    async def test_the_node_loads_even_when_the_page_cannot(self):
        del self.paths.models_dir
        with self.assertLogs("lora_manager_plus", "ERROR"):
            module = load_package()
        self.assertTrue(module.NODE_CLASS_MAPPINGS)


if __name__ == "__main__":
    unittest.main()
