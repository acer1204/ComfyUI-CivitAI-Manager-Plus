"""What the manager uses of the running ComfyUI. Except for the node, only this module knows its modules."""

import logging
import os

import folder_paths
from comfy.cli_args import args
from server import PromptServer

from . import older, routes
from .config import CATEGORIES
from .services import Services
from .util import MODEL_EXTS, path_key

log = logging.getLogger("lora_manager_plus")


class ComfyEnv:
    def __init__(self):
        # ComfyUI never serves user folders whose name begins with "__".
        self.data_dir = os.path.join(folder_paths.get_user_directory(), "__lora_manager_plus")
        self.models_dir = folder_paths.models_dir
        # With this option ComfyUI replaces the Content-Security-Policy of every page: no pictures from CivitAI.
        self.external_media_blocked = args.disable_api_nodes
        self._server = PromptServer.instance
        self._roots = {}  # category -> (ComfyUI's list, our list)

    @property
    def port(self):
        return getattr(self._server, "port", args.port)

    def category_keys(self):
        return [category for category in CATEGORIES if category in folder_paths.folder_names_and_paths]

    def roots(self, category):
        """Model folders without those that mean the same place. The first call for a category looks at the disk."""
        listed = folder_paths.get_folder_paths(category)
        known = self._roots.get(category)
        if known is None or known[0] != listed:
            distinct = {}
            for path in map(os.path.abspath, listed):
                distinct.setdefault(path_key(os.path.realpath(path)), path)
            known = self._roots[category] = (listed, list(distinct.values()))
        return list(known[1])

    def extensions(self, category):
        # No extension at all means every file. ComfyUI does not list GGUF files; other nodes load them.
        listed = folder_paths.folder_names_and_paths[category][1]
        return (MODEL_EXTS & set(listed) if listed else MODEL_EXTS) | {".gguf"}

    def invalidate(self, category):
        folder_paths.filename_list_cache.pop(category, None)

    def older_settings(self):
        """Settings files that ComfyUI-Lora-Manager may have left. Looks at the disk."""
        try:
            folders = folder_paths.get_folder_paths("custom_nodes")
        except KeyError:
            folders = []
        return older.settings_files(folders)

    def is_generating(self):
        return bool(self._server.prompt_queue.currently_running)

    def clients(self):
        return list(self._server.sockets)

    def send(self, event, data, sid):
        self._server.send_sync(event, data, sid)


def _copies():
    """The folders of this pack that have added the page: more than one when it is installed twice."""
    pages = [route.handler for route in PromptServer.instance.routes if getattr(route, "path", None) == "/loras-plus"]
    return [os.path.dirname(os.path.dirname(page.__code__.co_filename)) for page in pages]


def _warn(folders):
    log.error("LoRA Manager Plus is installed twice: %s. The page comes from the first one. "
              "Delete the older folder and start ComfyUI again. The settings are kept.", " and ".join(folders))


def install():
    """Add the manager to ComfyUI's server. Its parts start in the background as soon as the server runs."""
    server = PromptServer.instance
    if _copies():
        _warn([*_copies(), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))])
        return
    services = Services(ComfyEnv())
    routes.register(server.routes, services)

    async def start(app):
        if len(_copies()) > 1:  # version 0.1.0 does not look for others
            _warn(_copies())
        await services.claim()
        services.start_soon()

    server.app.on_startup.append(start)
