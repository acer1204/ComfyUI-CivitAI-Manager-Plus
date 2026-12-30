"""Model categories, and the settings kept in <data_dir>/settings.json."""

import os
import re
import threading
from urllib.parse import urlsplit

from .util import LmpError, check_component, read_json, write_json_atomic

# ComfyUI's folder name -> label (zh-TW, en), in the order of the page.
CATEGORIES = {
    "loras": ("LoRA", "LoRA"), "checkpoints": ("Checkpoint", "Checkpoint"),
    "diffusion_models": ("Diffusion Model", "Diffusion Model"), "text_encoders": ("Text Encoder", "Text Encoder"),
    "vae": ("VAE", "VAE"), "embeddings": ("Embedding", "Embedding"), "controlnet": ("ControlNet", "ControlNet"),
    "upscale_models": ("放大模型", "Upscaler"), "clip_vision": ("CLIP Vision", "CLIP Vision"),
    "hypernetworks": ("Hypernetwork", "Hypernetwork"),
}
DEFAULTS = {
    "civitai_api_key": "",
    "nsfw_mode": "hide",
    "path_template": "{base_model}/{kind}",
    "max_concurrent": 2,
    "examples_dir": "",
    "all_examples": False,
    "page_size": 100,
    "proxy": "",
    "import_on_check": True,
}
CHOICES = {"nsfw_mode": ("hide", "blur", "show"), "page_size": (20, 50, 100)}
TEMPLATE_TOKENS = ("base_model", "author", "model_name", "version_name", "type", "first_tag", "kind")
FORMAT = 2  # of settings.json
OLD_RULE = "{base_model}/{author}"  # the default before that; format 1 kept it with the first setting that was changed
KEY_ENV = ("CIVITAI_API_TOKEN", "CIVITAI_API_KEY", "CIVITAI_TOKEN")


class Settings:
    def __init__(self, data_dir):
        self._path = os.path.join(data_dir, "settings.json")
        self._turn = threading.Lock()  # each change writes the whole file
        self._stamp = self._look()
        self._take(read_json(self._path, {}, quarantine=True))

    def reload(self):
        """Take what another ComfyUI has saved since. True when it has set, changed or removed the password."""
        stamp, access = self._look(), self.access
        if stamp in (None, self._stamp):
            return False
        try:
            raw = read_json(self._path)
        except OSError:  # it is being replaced at this very moment
            return False
        self._stamp = stamp
        if raw is not None:
            self._take(raw)
        return self.access != access

    def _look(self):
        try:
            info = os.stat(self._path)
        except OSError:
            return None
        return info.st_size, info.st_mtime_ns

    def _take(self, raw):
        raw = raw if isinstance(raw, dict) else {}
        if "format" not in raw and raw.get("path_template") == OLD_RULE:
            raw = {**raw, "path_template": DEFAULTS["path_template"]}
        values = dict(DEFAULTS)
        for key in DEFAULTS:
            if key in raw:
                try:
                    values[key] = _check(key, raw[key])
                except LmpError:
                    pass
        self._values = values
        self.access = raw["access"] if isinstance(raw.get("access"), dict) else None

    def get(self, key):
        return self._values[key]

    def update(self, patch):
        """Validate everything first, then save. Unknown keys are ignored."""
        checked = {key: _check(key, value) for key, value in patch.items() if key in DEFAULTS}
        if checked:
            with self._turn:
                values = {**self._values, **checked}
                self._save(values, self.access)
                self._values = values
        return checked

    def set_access(self, access):
        """Password data of access.py (salted hash, never the password), or None."""
        with self._turn:
            self._save(self._values, access)
            self.access = access

    def public(self):
        return {key: value for key, value in self._values.items() if key != "civitai_api_key"}

    def api_key(self):
        """(key, "settings" | "env" | None)"""
        if self._values["civitai_api_key"]:
            return self._values["civitai_api_key"], "settings"
        for name in KEY_ENV:
            value = os.environ.get(name, "").strip()
            if value:
                return value, "env"
        return "", None

    def _save(self, values, access):
        data = {"format": FORMAT, **values}
        if access:
            data["access"] = access
        write_json_atomic(self._path, data, private=True)


def _check(key, value):
    def bad():
        raise LmpError("bad_setting", f"invalid value for {key}", params={"key": key})

    if key in CHOICES:
        if isinstance(value, bool) or value not in CHOICES[key]:
            bad()
        return value
    if isinstance(DEFAULTS[key], bool):
        if not isinstance(value, bool):
            bad()
        return value
    if key == "max_concurrent":
        if isinstance(value, bool) or not isinstance(value, int):
            bad()
        return min(5, max(1, value))
    if not isinstance(value, str) or len(value) > 1000 or any(ord(c) < 32 for c in value):
        bad()
    value = value.strip()
    if key == "civitai_api_key" and not re.fullmatch(r"[\x21-\x7e]*", value):
        bad()
    if key == "proxy" and value:
        try:
            parts = urlsplit(value)
            valid = parts.scheme in ("http", "https") and bool(parts.hostname) and (parts.port or 1) > 0
        except ValueError:
            valid = False
        if not valid:
            bad()
    if key == "path_template" and value:
        for part in value.split("/"):
            literal = part
            for token in TEMPLATE_TOKENS:
                literal = literal.replace("{" + token + "}", "x")
            if "{" in literal or "}" in literal:
                bad()
            try:
                check_component(literal)
            except LmpError:
                bad()
    return value
