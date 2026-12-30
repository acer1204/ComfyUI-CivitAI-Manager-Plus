"""The ComfyUI node: one LoRA loader that takes any number of LoRAs as text."""

import inspect
import logging
import os

import comfy.sd
import comfy.utils
import folder_paths

from . import lora_syntax
from .sidecar import trained_words

log = logging.getLogger("lora_manager_plus")

# Older versions of ComfyUI know no LoRA metadata.
_HAS_METADATA = ("return_metadata" in inspect.signature(comfy.utils.load_torch_file).parameters
                 and "lora_metadata" in inspect.signature(comfy.sd.load_lora_for_models).parameters)


class LoraLoaderPlus:
    CATEGORY = "LoRA Manager Plus"
    DESCRIPTION = ("載入多個 LoRA。用節點上的清單加入，或從 LoRA 管理頁送過來。\n"
                   "Loads any number of LoRAs. Add them in the list on the node or send them from the LoRA manager page.")
    SEARCH_ALIASES = ["lora", "load lora", "lora stack", "multi lora"]
    RETURN_TYPES = ("MODEL", "CLIP", "STRING", "STRING")
    RETURN_NAMES = ("MODEL", "CLIP", "trigger_words", "loaded_loras")
    OUTPUT_TOOLTIPS = ("The model with all LoRAs applied.", "The CLIP with all LoRAs applied, if one is connected.",
                       "Trigger words of the LoRAs that are switched on.", "The LoRAs that were applied, as <lora:…> text.")
    FUNCTION = "load"

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL", {"tooltip": "The diffusion model the LoRAs will be applied to."}),
                # web/comfyui/lora_list.js shows this text as a list.
                "loras": ("STRING", {"multiline": True, "default": "", "hidden": True,
                                     "tooltip": "<lora:name:strength> or <lora:name:model:clip>; // in front of a line switches it off."}),
            },
            "optional": {
                "clip": ("CLIP", {"tooltip": "The CLIP model the LoRAs will be applied to. Leave it open for model-only LoRAs."}),
            },
        }

    def __init__(self):
        self._files = {}  # (path, mtime_ns, size) -> arguments for the loader; only what the last run used

    def load(self, model, loras, clip=None):
        found = _find_files(loras, warn=True)
        missing = [entry.name for entry, _, path in found if path is None]
        if missing:
            names = "、".join(dict.fromkeys(missing))
            raise FileNotFoundError(f"找不到這些 LoRA 檔案：{names}\nLoRA files not found: {names}")

        used = [(entry, path) for entry, _, path in found
                if entry.strength_model or (clip is not None and entry.strength_clip)]
        keys = [_file_key(path) for _, path in used]
        self._files = {key: value for key, value in self._files.items() if key in keys}
        for (entry, path), key in zip(used, keys):
            if key not in self._files:
                self._files[key] = _load_file(path)
            lora, options = self._files[key]
            model, clip = comfy.sd.load_lora_for_models(
                model, clip, lora, entry.strength_model, entry.strength_clip, **options)
        return model, clip, _trigger_words(found), " ".join(lora_syntax.format_tag(entry) for entry, _ in used)

    @classmethod
    def IS_CHANGED(cls, loras=None, **_inputs):
        """Changes with the files and the trigger words, never with notes, tags or covers.

        `loras` is None while the text comes from a link: ComfyUI then compares the node behind the link.
        """
        found = _find_files(loras or "")
        files = [(name, _file_key(path)[1:] if path else None) for _, name, path in found]
        return repr((files, _trigger_words(found)))


def _find_files(text, warn=False):
    """[(entry, ComfyUI's file name, full path)] of the entries that are on. Name and path are None when missing."""
    files = folder_paths.get_filename_list("loras")
    found = []
    for entry in lora_syntax.parse(text):
        if not entry.enabled:
            continue
        name, ambiguous = lora_syntax.resolve(entry.name, files)
        path = folder_paths.get_full_path("loras", name) if name else None
        if ambiguous and warn:
            log.warning("several LoRA files fit the name %s, using %s", entry.name, name)
        elif name and warn and _folder(entry.name) not in ("", _folder(name)):
            log.warning("no LoRA file %s, using %s", entry.name, name)
        found.append((entry, name, path))
    return found


def _folder(name):
    return name.replace("\\", "/").rpartition("/")[0].casefold()


def _file_key(path):
    stat = os.stat(path)
    return path, stat.st_mtime_ns, stat.st_size


def _load_file(path):
    if _HAS_METADATA:
        lora, metadata = comfy.utils.load_torch_file(path, safe_load=True, return_metadata=True)
        return lora, {"lora_metadata": metadata}
    return comfy.utils.load_torch_file(path, safe_load=True), {}


def _trigger_words(found):
    words = (word.strip(" ,\n") for _, _, path in found if path for word in trained_words(path))
    return ", ".join(dict.fromkeys(word for word in words if word))


NODE_CLASS_MAPPINGS = {"LMP_LoraLoader": LoraLoaderPlus}
NODE_DISPLAY_NAME_MAPPINGS = {"LMP_LoraLoader": "LoRA Loader Plus"}
