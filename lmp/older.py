"""What ComfyUI-Lora-Manager, an older manager, has left on the disk. It is only read, never changed.

<stem>.metadata.json                         beside the model: CivitAI's answer under "civitai", and what the user changed
<example folder>/<sha256>/image_<n>.<ext>    example images, most of them made smaller; n = place in civitai.images
                          img_<hash>.<ext>   newer versions name them after the address: 16 digits of its sha256
                          custom_<id>.<ext>  pictures that the user has added
<example folder>/<library>/<sha256>/…        the same in older versions of that program

Everything here comes from another program and can be anything: only values of the right type are used.
All functions are synchronous; callers use a thread.
"""

import hashlib
import logging
import os
import re
import sys
from dataclasses import dataclass

from .civitai import image_json
from .examples import BLURRED, image_key
from .sidecar import (LORA_MANAGER, dict_of, id_of, is_from_lora_manager, number_of, read_object, text_of,
                      words_of)
from .util import MEDIA_EXTS, media_kind, path_key, sniff_media

log = logging.getLogger("lora_manager_plus")

APP_NAME = "ComfyUI-LoRA-Manager"
FOLDER_ENV = "LORA_MANAGER_SETTINGS_DIR"
OWN = "lora-manager:"   # in place of an address, for a picture that was never on CivitAI
# Values of "imported" in our own data, besides true: how far a model has been taken over.
TEXTS = "texts"              # words, tags and favourite are here; the images are on their way
NO_PICTURES = "no_pictures"  # all but the pictures of that program, whose folder was not there
UNKNOWN = "unknown"          # CivitAI does not know the model; when it is linked later, the rest follows
RATIO_OFF = 0.03        # a smaller copy has almost the same shape as its original

_HASH = re.compile(r"[0-9a-f]{64}")
_FOLDER = re.compile(r"lora[-_ ]?manager", re.IGNORECASE)
_PICTURE = re.compile(r"(image_\d{1,4}|img_[0-9a-f]{16}|custom_[0-9A-Za-z_-]{1,64})\.(?:" + "|".join(MEDIA_EXTS) + ")",
                      re.IGNORECASE)


@dataclass
class Saved:
    """What is known of a version without asking CivitAI."""
    model: dict | None  # a raw model as CivitAI gives it, with this one version
    images: list        # ImageJSON in the author's order
    files: dict         # image_key of an image → its file; also of the pictures in `own`
    own: list           # ImageJSON of the pictures that the user has added
    guessed: dict       # image_key → (nsfw_level, whether the prompt fits), where only the place in the list says
                        # which image a file shows


# ---------------------------------------------------------------- beside the model

def read(model_path):
    """The data of that program about a model, or {}."""
    data = read_object(os.path.splitext(model_path)[0] + LORA_MANAGER)
    return data if is_from_lora_manager(data) else {}


def cover_level(data):
    """The level of the cover beside the model, when that program knew it."""
    level = data.get("preview_nsfw_level")
    return level if isinstance(level, int) and not isinstance(level, bool) and level > 0 else None


def edits(data, fields, before, user, gone=False):
    """What the user had changed there and CivitAI's data would hide: a patch for sidecar.write_user_meta.

    fields: the data of CivitAI that is about to be stored, {} when CivitAI does not know the model.
    before: what our own file has said so far, without the edits in `user`.
    gone: `fields` come from that program too, because CivitAI no longer has the model.

    That program mixes the user's trigger words with those of the author. A word that CivitAI does not know may also
    be an old one of the author; it stays too, because nothing that worked before may be lost.
    """
    version = dict_of(data.get("civitai"))
    about = dict_of(version.get("model"))
    same = version_id_of(data) in (None, (fields or before).get("version_id"))
    if gone:
        known = before if before.get("version_id") == fields.get("version_id") else {}
        known = {**known, "tags": known.get("tags") or fields.get("tags")}
    else:
        known = fields or before
    patch = {}
    for name, theirs, not_mine, usable in (
            ("trained_words", words_of(version.get("trainedWords")), [], same),
            ("tags", words_of(data.get("tags")), words_of(about.get("tags")), same or bool(about.get("tags")))):
        now, lost = known.get(name) or [], []
        added = more(theirs, now + not_mine)
        if name == "trained_words" and name not in user and before.get("version_id") == known.get("version_id"):
            lost = more(before.get(name) or [], now + theirs)  # the author has taken them back since
        if not usable or not added + lost or not fields and not now:  # without data of CivitAI nothing hides them
            continue
        if name not in user:
            patch[name] = theirs + more(now, theirs) + lost if name == "trained_words" else now + added
        elif before.get(name) and len(more(added, words_of(user[name]))) == len(added):
            patch[name] = words_of(user[name]) + added  # they were hidden when the user made this list
    base_model, original = text_of(data.get("base_model")), text_of(version.get("baseModel"))
    if same and fields and "base_model" not in user and base_model and original \
            and base_model not in ("Unknown", original, fields.get("base_model")):
        patch["base_model"] = base_model
    return patch


def without_edits(data, known, before):
    """known, the meta of a file, without what the user had changed in that program: data of CivitAI for an equal file.

    Its trigger words are left out: nobody can tell those of the user from those of the author.
    """
    version = dict_of(data.get("civitai"))
    fields = before if before.get("version_id") else {
        "trained_words": None, "tags": words_of(dict_of(version.get("model")).get("tags")) or None,
        "base_model": text_of(version.get("baseModel"))}
    return {**known, **{key: fields[key] for key in ("trained_words", "tags", "base_model")}}


def follow(user, before, fields):
    """A patch for the lists of the user that began with those of another version, which the model was taken for."""
    patch = {}
    for name in ("trained_words", "tags"):
        mine, wrong = words_of(user.get(name)), before.get(name) or []
        if name in user and not more(wrong, mine):
            own = more(mine, wrong)
            right = fields.get(name) or []
            patch[name] = right + more(own, right) if own else None
    return patch


def version_id_of(data):
    """The version that program took the file for, or None."""
    return id_of(dict_of(data.get("civitai")).get("id"))


def more(words, known):
    """The words that are not among the known ones."""
    known = {word.casefold() for word in known}
    return [word for word in words if word.casefold() not in known]


def version_of(data):
    """(model, version) in the shape of CivitAI's answers, or None when that program did not know the model either."""
    raw = dict_of(data.get("civitai"))
    about, creator = dict_of(raw.get("model")), dict_of(raw.get("creator"))
    model_id, version_id = id_of(raw.get("modelId")), version_id_of(data)
    if not model_id or not version_id:
        return None
    creator = text_of(creator.get("username")) or text_of(dict_of(about.get("creator")).get("username"))
    version = {
        "id": version_id, "name": text_of(raw.get("name")), "baseModel": text_of(raw.get("baseModel")),
        "publishedAt": text_of(raw.get("publishedAt")), "trainedWords": words_of(raw.get("trainedWords")),
        "description": text_of(raw.get("description")), "nsfwLevel": _number(raw.get("nsfwLevel")),
        "files": [_file(file) for file in _dicts(raw.get("files")) if id_of(file.get("id"))],
        "images": [_raw_image(image) for image in _dicts(raw.get("images")) if text_of(image.get("url"))],
    }
    model = {
        "id": model_id, "name": text_of(about.get("name")) or text_of(data.get("model_name")), "type": text_of(about.get("type")),
        "creator": {"username": creator} if creator else None, "nsfw": about.get("nsfw") is True,
        "nsfwLevel": _number(about.get("nsfwLevel")), "tags": words_of(about.get("tags")) or words_of(data.get("tags")),
        "description": text_of(about.get("description")) or text_of(data.get("modelDescription")),
        "modelVersions": [version],
    }
    return model, version


def _file(raw):
    metadata, hashes = dict_of(raw.get("metadata")), dict_of(raw.get("hashes"))
    return {
        "id": id_of(raw["id"]), "name": text_of(raw.get("name")), "sizeKB": _number(raw.get("sizeKB")),
        "type": text_of(raw.get("type")), "primary": raw.get("primary") is True, "downloadUrl": text_of(raw.get("downloadUrl")),
        "metadata": {key: text_of(metadata.get(key)) for key in ("format", "fp")},
        "hashes": {key: text_of(hashes.get(key)) for key in ("SHA256", "AutoV1")},
        **{key: text_of(raw.get(key)) for key in ("pickleScanResult", "virusScanResult")},
    }


# ---------------------------------------------------------------- its example images

def settings_files(custom_nodes_folders):
    """Where that program may keep its settings: in its own folder, also when it is switched off, or in the user's."""
    chosen = os.environ.get(FOLDER_ENV, "").strip()
    folders = [chosen] if chosen else []
    for parent in custom_nodes_folders:
        for place in (parent, os.path.join(parent, ".disabled")):
            folders += [os.path.join(place, name) for name in _names(place) if _FOLDER.search(name)]
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    if base:
        folders.append(os.path.join(base, APP_NAME))
    return [os.path.join(folder, "settings.json") for folder in folders]


def example_folders(settings):
    """The folders with example images that these settings name. Nothing else of the settings is looked at."""
    folders = {}
    for path in settings:
        folder = text_of(read_object(path).get("example_images_path"))
        if folder and os.path.isabs(folder) and os.path.isdir(folder):
            folders.setdefault(path_key(folder), folder)
    return list(folders.values())


def away(settings):
    """A folder with example images that these settings name and that is not there now, or None."""
    folders = (text_of(read_object(path).get("example_images_path")) for path in settings)
    return next((folder for folder in folders if folder and os.path.isabs(folder) and not os.path.isdir(folder)), None)


def has_pictures(model_path, settings):
    """Has that program saved pictures of a model that can be reached now?"""
    return bool(_pictures(example_folders(settings), read(model_path).get("sha256")))


def has_own(model_path):
    """Has the user added pictures to a model there?"""
    raw = dict_of(read(model_path).get("civitai"))
    return bool(_dicts(raw.get("customImages"))) or any(not text_of(item.get("url")) for item in _dicts(raw.get("images")))


def saved(model_paths, version_id, settings, is_media_url):
    """Saved of a version, from all of its files, or None when they say nothing.

    version_id: None for a file that CivitAI does not know; only the user's own pictures count then, as for a file
    that was taken for another version there.
    is_media_url: tells whether a picture can be fetched from an address.
    """
    folders = example_folders(settings)
    result = Saved(None, [], {}, [], {})
    for path in model_paths:
        data = read(path)
        found = version_of(data)
        if found and found[1]["id"] != version_id:
            found = None
        fits = bool(found) or version_id is None
        part = _saved(found, data, _pictures(folders, data.get("sha256")), is_media_url, fits)
        result.model = result.model or part.model
        there = {image_key(image): image for image in result.images + result.own}
        result.images += [image for image in part.images if image_key(image) not in there]
        for image in part.own:  # perhaps the user has described it in one of the copies only
            known = there.get(image_key(image))
            if known is None:
                result.own.append(image)
                continue
            known["nsfw_level"] = max(known["nsfw_level"], image["nsfw_level"])
            if not known["meta"]:
                known.update(meta=image["meta"], has_meta=image["has_meta"])
        for key, file in part.files.items():
            if key not in result.files:
                result.files[key] = file
                if key in part.guessed:
                    result.guessed[key] = part.guessed[key]
    # Pictures of the user that only the data of a copy lists which is gone: nobody knows their level any more.
    level = max([BLURRED, *(image["nsfw_level"] for image in result.images)])
    if any(image["nsfw_level"] >= BLURRED for image in result.images):
        for image in result.own:
            image["nsfw_level"] = image["nsfw_level"] or level
    for path in model_paths:
        data = read(path)
        for name, file in _pictures(folders, data.get("sha256")).items():
            if name.startswith("custom_"):
                _add_own(result, data, {}, file, level)
    return result if result.model or result.own else None


def _saved(found, data, files, is_media_url, fits):
    """fits: nothing says that the images of the list belong to another model."""
    raw = dict_of(data.get("civitai"))
    listed = raw.get("images") if isinstance(raw.get("images"), list) else []
    result = Saved(found and found[0], [], {}, [], {})
    stems = {os.path.splitext(name)[0]: name for name in files}
    # Images of another model say nothing about those that the user has added to this one.
    adult = max((image_json(_raw_image(item))["nsfw_level"] for item in _dicts(listed) if fits), default=0)
    bound = {text_of(item.get("localFile")).lower() for item in _dicts(listed) if text_of(item.get("localFile"))}
    looks = {}  # name → (kind, width / height)

    def file_of(item, place):
        """(name, whether that is certain) of the file that shows an entry of the list."""
        name = (text_of(item.get("localFile")) or "").lower()
        if name:  # that program has filled in names with a number by the place, too
            return (name if name in files else None), not name.startswith("image_")
        address = text_of(item.get("url"))
        if address:
            name = stems.get("img_" + hashlib.sha256(address.encode("utf-8", "surrogatepass")).hexdigest()[:16])
            if name:
                return name, True
        name = stems.get(f"image_{place}")
        return (None if name in bound or item.get("archivedFromCivitai") else name), False

    def look(name):
        if name not in looks:
            looks[name] = _look(files[name])
        return looks[name]

    pairs = []
    for place, item in enumerate(listed):
        if not isinstance(item, dict):
            continue
        name, certain = file_of(item, place)
        if not text_of(item.get("url")):  # that program lists pictures of the user here too
            _add_own(result, data, item, name and files[name], adult)
        elif found:
            image = image_json(_raw_image(item))
            image["online"] = is_media_url(image["url"])
            result.images.append(image)
            if name:
                pairs.append((image, name, certain))
    # The list may have got another order since the files were numbered. Sometimes that shows.
    in_order = all(int(stem[6:]) < len(listed) for stem in stems if stem.startswith("image_")) \
        and all(_fits(look(name), image) for image, name, certain in pairs if not certain and look(name))
    for image, name, certain in pairs:
        if _fits(look(name), image):
            result.files[image_key(image)] = files[name]
            if not certain:  # the strictest level of the images that it may show
                level = max(other["nsfw_level"] for other in result.images if _fits(look(name), other))
                # Out of order it may even be an image that is no longer in the list.
                result.guessed[image_key(image)] = (level if in_order else max(level, BLURRED), in_order)
    for item in _dicts(raw.get("customImages")):
        name = stems.get(f"custom_{item.get('id')}".lower())
        _add_own(result, data, item, name and files[name], adult)
    return result


def _add_own(result, data, item, file, adult):
    """adult: the highest level of the model's images. That program says 0 when the user has given no level."""
    if not file or _look(file) is None:
        return
    name = f"{data['sha256'].strip().lower()[:16]}/{os.path.splitext(os.path.basename(file))[0]}"
    image = {**image_json(_raw_image({**item, "url": None, "id": None})), "url": OWN + name, "thumb_url": None,
             "type": media_kind(file), "online": False, "own": True}
    if adult >= BLURRED:
        image["nsfw_level"] = image["nsfw_level"] or adult
    if image_key(image) not in result.files:
        result.own.append(image)
        result.files[image_key(image)] = file


def _raw_image(raw):
    level = raw.get("nsfwLevel")
    return {
        "url": text_of(raw.get("url")), "id": id_of(raw.get("id")), "type": text_of(raw.get("type")),
        "width": _number(raw.get("width")), "height": _number(raw.get("height")),
        "nsfwLevel": level if isinstance(level, str) else _number(level), "hasMeta": raw.get("hasMeta") is True,
        "meta": raw.get("meta") if isinstance(raw.get("meta"), dict) else None,
    }


def _pictures(folders, sha256):
    """{name in lower case: file} of a model."""
    name = sha256.strip().lower() if isinstance(sha256, str) else ""
    if not _HASH.fullmatch(name):
        return {}
    for folder in folders:
        found = _pictures_in(os.path.join(folder, name))
        if not found:  # older versions: one folder more
            parts = [part for part in _names(folder) if not _HASH.fullmatch(part.lower())]
            found = next(filter(None, (_pictures_in(os.path.join(folder, part, name)) for part in parts)), None)
        if found:
            return found
    return {}


def _pictures_in(folder):
    return {file.lower(): os.path.join(folder, file) for file in sorted(_names(folder)) if _PICTURE.fullmatch(file)}


def _look(file):
    """(kind, width / height or None) of a picture or video, None when it is neither."""
    try:
        with open(file, "rb") as f:
            kind = sniff_media(f.read(32))
        if kind is None:
            return None
        if media_kind(f"x.{kind}") == "video":
            return "video", None
        from PIL import Image
        with Image.open(file) as picture:
            return "image", picture.width / picture.height
    except Exception as error:  # Pillow raises whatever it likes about a damaged file
        log.info("cannot use %s: %s", file, error)
        return None


def _fits(look, image):
    """Can the file be a copy of the image?"""
    if look is None or look[0] != image["type"]:
        return False
    if look[1] is None or not image["width"] or not image["height"]:
        return True
    return abs(look[1] / (image["width"] / image["height"]) - 1) <= RATIO_OFF


# -- values of another program

def _names(folder):
    try:
        return os.listdir(folder)
    except OSError:
        return []


def _dicts(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _number(value):
    """A size or a level: never below 0."""
    value = number_of(value)
    return value if value is not None and value >= 0 else None
