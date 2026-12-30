"""Favourites in <data_dir>/favorites.json, for installed files and for CivitAI models alike."""

import os
import threading

from .util import now_str, read_json, write_json_atomic

INFO_KEYS = ("name", "type", "creator", "base_model", "thumb_url", "nsfw_level")


class Favorites:
    """key "m:<model_id>" when the CivitAI model is known, else "f:<category>/<rel>".

    Changes write a small file at once: call them through a thread. Reading is memory only.
    """

    def __init__(self, data_dir):
        self._path = os.path.join(data_dir, "favorites.json")
        raw = read_json(self._path, [], quarantine=True)
        self._items = {item["key"]: item for item in (raw if isinstance(raw, list) else [])
                       if isinstance(item, dict) and isinstance(item.get("key"), str)}
        self._lock = threading.Lock()

    def is_favorite(self, entry_or_model_id):
        return any(key in self._items for key in _keys(entry_or_model_id))

    def set(self, entry_or_info, value):
        self.set_many([entry_or_info], value)

    def set_many(self, targets, value):
        with self._lock:
            changed = False
            for target in targets:
                keys = _keys(target)
                present = [key for key in keys if key in self._items]
                if value and not present:
                    self._items[keys[0]] = {"key": keys[0], **_info(target), "added_at": now_str()}
                    changed = True
                elif not value and present:
                    for key in present:
                        del self._items[key]
                    changed = True
            if changed:
                self._save()

    def list(self):
        """Newest first."""
        return [dict(item) for item in list(self._items.values())[::-1]]

    def moved(self, old, new):
        """A file got another name or place. Call it after the library knows the new entry."""
        self._rekey(file_key(old), new)

    def linked(self, entry):
        """A file is now known as a CivitAI model."""
        if entry.meta["model_id"]:
            self._rekey(file_key(entry), entry)

    def forget_file(self, entry):
        """The file is gone. The favourite of a CivitAI model stays: it can be downloaded again."""
        with self._lock:
            if self._items.pop(file_key(entry), None):
                self._save()

    def _rekey(self, old_key, entry):
        new_key = _keys(entry)[0]
        with self._lock:
            item = self._items.get(old_key)
            if item is None or old_key == new_key:
                return
            moved = {**item, **_info(entry), "key": new_key}
            # Same place in the list; an existing favourite of the model wins.
            self._items = {(new_key if key == old_key else key): (moved if key == old_key else value)
                           for key, value in self._items.items() if key != old_key or new_key not in self._items}
            self._save()

    def _save(self):
        write_json_atomic(self._path, list(self._items.values()))


def file_key(entry):
    return f"f:{entry.category}/{entry.rel}"


def _keys(target):
    """All keys that can mark this target, the preferred one first."""
    if isinstance(target, int):
        return [f"m:{target}"]
    if isinstance(target, dict):  # an item of list(), or what the page knows about a CivitAI model
        return [target.get("key") or f"m:{target['model_id']}"]
    model_id = target.meta["model_id"]
    return [f"m:{model_id}", file_key(target)] if model_id else [file_key(target)]


def _info(target):
    if isinstance(target, dict):
        return {"model_id": target["model_id"], **{key: target.get(key) for key in INFO_KEYS}}
    meta = target.meta
    return {"model_id": meta["model_id"], "name": meta["model_name"] or target.stem, "type": meta["content_type"],
            "creator": meta["creator"], "base_model": meta["base_model"], "thumb_url": None,
            "nsfw_level": meta["nsfw_level"]}
