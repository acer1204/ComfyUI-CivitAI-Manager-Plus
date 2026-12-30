"""Model information in small files beside the model.

<stem>.json is the file we write. It is shared with CivitAI-Manager-Plus and A1111, so every write
reads the file first and keeps the keys we do not know. User edits live under "lmp" and always win.
All functions are synchronous; callers use a thread and hold the lock of the model path for writes.
"""

import json
import logging
import os
import re
import struct
from collections.abc import Mapping

from .util import LmpError, MEDIA_EXTS, media_kind, read_json, write_json_atomic

log = logging.getLogger("lora_manager_plus")

MAIN = ".json"
LORA_MANAGER = ".metadata.json"
CIVITAI_INFO = ".civitai.info"
METADATA_SUFFIXES = (MAIN, LORA_MANAGER, CIVITAI_INFO)
PREVIEW_SUFFIXES = tuple(f".preview.{ext}" for ext in MEDIA_EXTS) + tuple(f".{ext}" for ext in MEDIA_EXTS)
COMPANION_SUFFIXES = METADATA_SUFFIXES + (".txt", ".yaml") + PREVIEW_SUFFIXES

CIVITAI_KEYS = ("sha256", "model_id", "version_id", "model_name", "version_name", "download_date", "published_at",
                "trained_words", "tags", "base_model", "content_type", "creator", "nsfw_level", "file_id")
USER_KEYS = ("base_model", "tags", "trained_words", "notes", "strength_model", "strength_clip", "own_cover",
             "imported")
META_KEYS = CIVITAI_KEYS + ("base_model_source", "notes", "strength_model", "strength_clip", "user", "to_import")

IMPORTED = (True, "no_pictures", "unknown")  # what "imported" says when nothing is left to do now, see older.py

# The tags that CivitAI sorts models by. Each model has one of them, at any place of the list. Its "base model" is not
# here: nearly every checkpoint has that one, so it says nothing.
KINDS = frozenset(("action", "animal", "assets", "background", "buildings", "celebrity", "character", "clothing",
                   "concept", "objects", "poses", "style", "tool", "vehicle"))

MAX_HEADER = 10_000_000  # parsing one of this size stops the whole program for a second
_A1111_BASE = {"SD1": "SD 1.5", "SD2": "SD 2.1", "SDXL": "SDXL 1.0"}


def kind_of(tags):
    """What a model is for, "style" or "character", by its tags. None when they do not say it."""
    return next((tag.lower() for tag in words_of(tags) if tag.lower() in KINDS), None)


# ---------------------------------------------------------------- reading

def read_meta(model_path, siblings=None):
    """Everything known about a model file, user edits first, then the sidecars, then its own header.

    to_import: ComfyUI-Lora-Manager knew this model, and nobody has taken over all that it knew (see older.py).
    """
    main, meta = _without_edits(model_path, siblings)
    for key, value in _from_a1111(main).items():
        if meta[key] in (None, []):
            meta[key] = value

    user = main.get("lmp") if isinstance(main.get("lmp"), dict) else {}
    meta["user"] = user
    meta["to_import"] = bool(meta["to_import"]) and user.get("imported") not in IMPORTED
    if meta["base_model"]:
        meta["base_model_source"] = "civitai"
    if text_of(user.get("base_model")):
        meta["base_model"], meta["base_model_source"] = text_of(user["base_model"]), "user"
    elif not meta["base_model"]:
        meta["base_model"] = infer_base_model(read_safetensors_header(model_path))
        meta["base_model_source"] = "header" if meta["base_model"] else None
    for key in ("tags", "trained_words"):
        if key in user:
            meta[key] = words_of(user[key])
    if isinstance(user.get("notes"), str):
        meta["notes"] = user["notes"]
    for key in ("strength_model", "strength_clip"):
        if number_of(user.get(key)) is not None:
            meta[key] = number_of(user[key])
    return meta


def own_meta(model_path):
    """What our own file says without the edits of the user, and nothing of other managers."""
    return _from_main(read_object(existing(os.path.splitext(model_path)[0], (MAIN,)).get(MAIN)))


def civitai_meta(model_path):
    """The data of CivitAI without the edits of the user, to store it beside an equal file."""
    return _without_edits(model_path)[1]


def _without_edits(model_path, siblings=None):
    """(what our own file says, the meta from it and from the files of other managers)"""
    files = existing(os.path.splitext(model_path)[0], METADATA_SUFFIXES, siblings)
    main = read_object(files.get(MAIN))
    meta = _from_main(main)
    for suffix, convert in ((LORA_MANAGER, _from_lora_manager), (CIVITAI_INFO, _from_civitai_info)):
        data = read_object(files.get(suffix))
        if suffix == LORA_MANAGER:
            meta["to_import"] = is_from_lora_manager(data)
        other = convert(data, os.path.basename(model_path))
        # Data of another version (a wrong match that the user corrected) must not fill gaps.
        foreign = meta["version_id"] and other.get("version_id") not in (None, meta["version_id"])
        for key, value in other.items():
            if meta[key] in (None, []) and not (foreign and key in CIVITAI_KEYS):
                meta[key] = value
    return main, meta


def trained_words(model_path):
    """Trigger words for the node: those of the user if he set any, else CivitAI's."""
    return read_meta(model_path)["trained_words"]


def companion_files(model_path, siblings=None):
    """Existing files that belong to this stem. `siblings`: names in the folder, or {normcase(name): name}."""
    return list(existing(os.path.splitext(model_path)[0], COMPANION_SUFFIXES, siblings).values())


def find_preview(model_path, siblings=None):
    path = next(iter(existing(os.path.splitext(model_path)[0], PREVIEW_SUFFIXES, siblings).values()), None)
    return (path, media_kind(path)) if path else None


def existing(stem, suffixes, siblings=None):
    """{suffix: path} of the files <stem><suffix> that exist, in the order of `suffixes`."""
    if siblings is None:
        return {suffix: stem + suffix for suffix in suffixes if os.path.isfile(stem + suffix)}
    if not isinstance(siblings, Mapping):
        siblings = {os.path.normcase(name): name for name in siblings}
    folder, name = os.path.split(stem)
    key = os.path.normcase(name)
    return {suffix: os.path.join(folder, siblings[key + suffix]) for suffix in suffixes if key + suffix in siblings}


def read_object(path):
    if path is None:
        return {}
    try:
        data = read_json(path)
    except OSError as error:
        log.warning("cannot read %s: %s", path, error)
        return {}
    return data if isinstance(data, dict) else {}


def _from_main(data):
    meta = dict.fromkeys(META_KEYS)
    for key in ("sha256", "model_name", "version_name", "download_date", "published_at", "base_model",
                "content_type", "creator"):
        meta[key] = text_of(data.get(key))
    for key in ("model_id", "version_id", "file_id"):
        meta[key] = id_of(data.get(key))
    meta["nsfw_level"] = _level(data.get("nsfw_level"))
    for key in ("tags", "trained_words"):
        meta[key] = words_of(data.get(key))
    return meta


def is_from_lora_manager(data):
    return isinstance(data.get("civitai"), dict) or isinstance(data.get("sha256"), str)


def _from_lora_manager(data, file_name):
    """<stem>.metadata.json of ComfyUI-Lora-Manager."""
    version = dict_of(data.get("civitai"))
    meta = _from_version(version, file_name)
    name = text_of(data.get("model_name"))
    tips = dict_of(_parse(data.get("usage_tips")))
    base_model = text_of(data.get("base_model"))
    meta.update({
        # Without a CivitAI match that program stores the file name as model name.
        "model_name": meta["model_name"] or (name if name != text_of(data.get("file_name")) else None),
        "sha256": text_of(data.get("sha256")) or meta["sha256"],
        "base_model": (base_model if base_model != "Unknown" else None) or meta["base_model"],
        "tags": words_of(data.get("tags")) or meta["tags"],
        "creator": text_of(dict_of(version.get("creator")).get("username")),
        "nsfw_level": _level(data.get("preview_nsfw_level")) or meta["nsfw_level"],
        "notes": text_of(data.get("notes")),
        "strength_model": number_of(tips.get("strength")),
        "strength_clip": number_of(tips.get("clip_strength")),
    })
    return meta


def _from_civitai_info(data, file_name):
    """<stem>.civitai.info: one raw CivitAI version."""
    return _from_version(data, file_name)


def _from_version(version, file_name):
    model = dict_of(version.get("model"))
    raw_files = version.get("files")
    files = [f for f in raw_files if isinstance(f, dict)] if isinstance(raw_files, list) else []
    file = next((f for f in files if f.get("name") == file_name), None) or \
        next((f for f in files if f.get("primary")), {})
    return {
        "sha256": text_of(dict_of(file.get("hashes")).get("SHA256")),
        "file_id": id_of(file.get("id")),
        "model_id": id_of(version.get("modelId")),
        "version_id": id_of(version.get("id")),
        "model_name": text_of(model.get("name")),
        "version_name": text_of(version.get("name")),
        "content_type": text_of(model.get("type")),
        "base_model": text_of(version.get("baseModel")),
        "published_at": text_of(version.get("publishedAt")),
        "trained_words": words_of(version.get("trainedWords")),
        "tags": words_of(model.get("tags")),
        "nsfw_level": _level(version.get("nsfwLevel")),
    }


def _from_a1111(data):
    return {
        "trained_words": words_of(data.get("activation text")),
        "notes": text_of(data.get("notes")),
        "strength_model": number_of(data.get("preferred weight")) or None,  # 0 means "not set" there
        "base_model": _A1111_BASE.get(text_of(data.get("sd version"))),
    }


# -- values of other programs are never trusted to have the right type

def dict_of(value):
    return value if isinstance(value, dict) else {}


def _parse(text):
    try:
        return json.loads(text) if isinstance(text, str) else None
    except (ValueError, RecursionError):
        return None


def text_of(value):
    return (value.strip() or None) if isinstance(value, str) else None


def id_of(value):
    if isinstance(value, str) and re.fullmatch(r"\d{1,15}", value):
        value = int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 10 ** 15 else None


def _level(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def number_of(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not abs(value) < 1e15:
        return None
    return value


def words_of(value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    cleaned = (item.strip().strip(",").strip() for item in value if isinstance(item, str))
    return list(dict.fromkeys(item for item in cleaned if item))


# ---------------------------------------------------------------- writing

def write_civitai_meta(model_path, fields):
    """Merge CivitAI values. A value of None never replaces a known one of the same version."""
    path, data = _load_for_write(model_path)
    known = data.get("version_id")
    if known and fields.get("version_id") and id_of(known) != fields["version_id"]:
        for key in CIVITAI_KEYS:
            if key != "download_date":  # belongs to the file, not to the version
                data.pop(key, None)
    data.update({key: fields[key] for key in CIVITAI_KEYS if fields.get(key) is not None})
    _save(path, data)


def write_user_meta(model_path, patch):
    """Change user edits. None removes the edit, so CivitAI's value shows again."""
    path, data = _load_for_write(model_path)
    user = dict(dict_of(data.get("lmp")))
    for key in USER_KEYS:
        if key in patch:
            if patch[key] is None:
                user.pop(key, None)
            else:
                user[key] = patch[key]
    data["lmp"] = {**user, "schema": 1}
    _save(path, data)


def _load_for_write(model_path):
    path = os.path.splitext(model_path)[0] + MAIN
    try:
        data = read_json(path)
    except OSError as error:
        log.warning("cannot read %s: %s", path, error)
        data = None
    if data is None and not os.path.lexists(path):
        data = {}
    if not isinstance(data, dict):
        raise LmpError("sidecar_unreadable", f"{os.path.basename(path)} is not a JSON object", status=409,
                       params={"name": os.path.basename(path)})
    return path, data


def _save(path, data):
    try:
        write_json_atomic(path, data)
    except OSError as error:
        log.warning("cannot write %s: %s", path, error)
        raise LmpError("write_failed", str(error), status=500, params={"name": os.path.basename(path)}) from error


# ---------------------------------------------------------------- safetensors header

def read_safetensors_header(path):
    """The JSON header as a dict. {} for other formats and damaged files."""
    if os.path.splitext(path)[1].lower() not in (".safetensors", ".sft"):
        return {}
    try:
        with open(path, "rb") as f:
            length = struct.unpack("<Q", f.read(8))[0]
            if length > MAX_HEADER:
                return {}
            header = json.loads(f.read(length))
    except (OSError, ValueError, RecursionError, struct.error):
        return {}
    return header if isinstance(header, dict) else {}


# Values written by kohya, musubi-tuner, ai-toolkit and the modelspec standard, letters and digits only.
_ARCHITECTURES = (
    ("stablediffusionxl", "SDXL 1.0"), ("sdxl", "SDXL 1.0"),
    ("stablediffusionv1", "SD 1.5"), ("sdv1", "SD 1.5"), ("sd1", "SD 1.5"),
    ("stablediffusionv2", "SD 2.1"), ("sdv2", "SD 2.1"), ("sd2", "SD 2.1"),
    ("stablediffusion35", "SD 3.5"), ("sd35", "SD 3.5"), ("stablediffusion3", "SD 3"), ("sd3", "SD 3"),
    ("flux1kontext", "Flux.1 Kontext"), ("fluxkontext", "Flux.1 Kontext"), ("flux1schnell", "Flux.1 S"),
    ("flux1", "Flux.1 D"), ("flux2dev", "Flux.2 D"),
    ("hunyuanvideo", "Hunyuan Video"), ("wan2", "Wan Video"), ("qwenimage", "Qwen"),
    ("chroma", "Chroma"), ("lumina", "Lumina"), ("auraflow", "AuraFlow"), ("hidream", "HiDream"),
    ("anima", "Anima"), ("minimaxh3", "MiniMax H3"),
)
# These are trained as SDXL; only the name of the training checkpoint tells them apart.
_SDXL_FAMILIES = (("illustrious", "Illustrious"), ("noob", "NoobAI"), ("pony", "Pony"))


def infer_base_model(header):
    info = dict_of(header.get("__metadata__"))
    for key in ("ss_base_model_version", "modelspec.architecture"):
        value = re.sub(r"[^a-z0-9]", "", str(info.get(key) or "").lower())
        found = next((name for prefix, name in _ARCHITECTURES if value.startswith(prefix)), None)
        if found == "SDXL 1.0":
            checkpoint = str(info.get("ss_sd_model_name") or "").lower()
            return next((name for word, name in _SDXL_FAMILIES if word in checkpoint), found)
        if found:
            return found
    return None


_TRAINING_FIELDS = {
    "output_name": "ss_output_name", "trained_on": "ss_sd_model_name", "network_dim": "ss_network_dim",
    "network_alpha": "ss_network_alpha", "resolution": "ss_resolution", "images": "ss_num_train_images",
    "epochs": "ss_num_epochs", "steps": "ss_steps", "clip_skip": "ss_clip_skip", "comment": "ss_training_comment",
}


def training_fields(header, max_tags=30):
    """The few header values a person can use, as text, plus the most frequent training tags."""
    info = dict_of(header.get("__metadata__"))
    fields = {name: str(info[key]) for name, key in _TRAINING_FIELDS.items()
              if info.get(key) not in (None, "", "None")}
    counts = {}
    for tags in dict_of(_parse(info.get("ss_tag_frequency"))).values():
        for tag, count in dict_of(tags).items():
            if number_of(count) is not None and tag.strip():
                counts[tag.strip()] = counts.get(tag.strip(), 0) + count
    if counts:
        fields["tags"] = sorted(counts, key=counts.get, reverse=True)[:max_tags]
    return fields
