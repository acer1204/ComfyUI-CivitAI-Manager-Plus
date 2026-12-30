"""LoRA Manager Plus: a model manager page and a LoRA loader node for ComfyUI."""

import logging

from .lmp.nodes import NODE_CLASS_MAPPINGS, NODE_DISPLAY_NAME_MAPPINGS

WEB_DIRECTORY = "./web/comfyui"
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]

try:
    from .lmp.comfy_env import install
    install()
except Exception:
    # Workflows that use the node must load even then.
    logging.getLogger("lora_manager_plus").exception("the LoRA manager page is not available")
