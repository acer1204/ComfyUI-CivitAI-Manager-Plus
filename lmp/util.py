"""Small helpers shared by every module. No ComfyUI and no aiohttp imports here."""

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import unicodedata
import weakref
from contextlib import asynccontextmanager
from pathlib import Path

log = logging.getLogger("lora_manager_plus")

MODEL_EXTS = frozenset({".safetensors", ".ckpt", ".pt", ".pt2", ".bin", ".pth", ".sft", ".gguf"})
MEDIA_EXTS = ("png", "jpg", "jpeg", "webp", "gif", "avif", "mp4", "webm")
VIDEO_EXTS = frozenset({"mp4", "webm"})
MEDIA_MIME = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp",
    "gif": "image/gif", "avif": "image/avif", "mp4": "video/mp4", "webm": "video/webm",
}
PART_SUFFIX = ".lmp-part"
TMP_SUFFIX = ".lmp-tmp"

# It can only be read by setting it, which is not safe later, when threads run.
_UMASK = os.umask(0o022)
os.umask(_UMASK)

_BAD_CHARS = re.compile(r'[<>:"/\\|?*]')
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])$", re.IGNORECASE)
MAX_COMPONENT = 180
MAX_WINDOWS_PATH = 259


class LmpError(Exception):
    """The one exception type that reaches HTTP. The page translates `code` with `params`."""

    def __init__(self, code, message="", status=400, params=None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status
        self.params = params or {}

    def as_dict(self):
        return {"code": self.code, "params": self.params}


# ---------------------------------------------------------------- JSON files

def read_json(path, default=None, quarantine=False):
    """Read a JSON file. Missing → default. Damaged → default, and with quarantine the file is set aside."""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (ValueError, RecursionError):
        log.warning("not valid JSON: %s", path)
        if quarantine:
            try:
                os.replace(path, f"{path}.corrupt-{int(time.time())}")
            except OSError:
                pass
        return default


def json_text(data, **options):
    """JSON that every file and database takes: half an emoji, left by a program that cut a text, stays an escape."""
    text = json.dumps(data, ensure_ascii=False, **options)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = json.dumps(data, **options)
    return text


def write_json_atomic(path, data, indent=2, private=False):
    write_bytes_atomic(path, json_text(data, indent=indent).encode("utf-8"), private)


def write_bytes_atomic(path, data, private=False):
    """Write through a temp file in the same folder, so a crash never leaves half a file.

    private: nobody but the owner may read it. Otherwise it gets the rights of an ordinary new file.
    """
    path = os.fspath(path)
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=TMP_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())  # else a power cut can leave the new name with zeros in it
        if os.name != "nt" and not private:  # mkstemp makes private files
            os.chmod(tmp, 0o666 & ~_UMASK)
        replace_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def replace_retry(src, dst):
    # Virus scanners and thumbnailers on Windows hold files for a moment.
    for attempt in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))


# ---------------------------------------------------------------- names and paths

def _strip_invisible(text):
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs"))


def _is_reserved(name):
    return bool(_RESERVED.match(name.split(".", 1)[0].rstrip(" ")))


def safe_component(name, fallback="_", max_len=MAX_COMPONENT, keep_ext=False):
    """Turn any text from CivitAI into one valid file or folder name, never a hidden one."""
    text = _strip_invisible(str(name or ""))
    text = _BAD_CHARS.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip(". ")
    if len(text) > max_len:
        stem, ext = os.path.splitext(text) if keep_ext else (text, "")
        text = stem[: max_len - len(ext)].rstrip(". ") + ext
    if not text:
        text = fallback
    if _is_reserved(text):
        text = "_" + text
    return text


def check_component(name):
    """Reject a file or folder name typed by the user. Returns it unchanged when it is fine."""
    def bad(reason):
        raise LmpError("bad_name", f"invalid name: {reason}", params={"reason": reason, "name": str(name)[:80]})

    if not isinstance(name, str) or not name.strip():
        bad("empty")
    if _BAD_CHARS.search(name) or _strip_invisible(name) != name:
        bad("chars")
    if name in (".", "..") or name != name.strip() or name.endswith("."):
        bad("edges")
    if _is_reserved(name):
        bad("reserved")
    if len(name) > MAX_COMPONENT:
        bad("too_long")
    return name


def split_folder(folder):
    """'a/b' from a client → ['a', 'b']; '' → []. Anything that could leave the root is refused."""
    if folder in (None, ""):
        return []
    if not isinstance(folder, str):
        raise LmpError("bad_name", "folder must be text", params={"reason": "chars", "name": ""})
    return [check_component(part) for part in folder.replace("\\", "/").split("/")]


def path_key(path):
    """The same text for every spelling of a path. SQLite takes it even when a name holds half an emoji."""
    return os.path.normcase(os.path.abspath(path)).encode("utf-8", "xmlcharrefreplace").decode("utf-8")


def entry_id(path):
    return hashlib.sha256(path_key(path).encode("utf-8")).hexdigest()[:24]


def is_inside(path, root):
    """Lexical test on already normalised paths; the root itself counts as inside."""
    path, root = path_key(path), path_key(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def join_inside(root, parts, links=()):
    """Join checked parts to a model root.

    The result must be inside the root by name, and by its real location inside the root's real
    location or one of `links` (real paths of folder links that the scan found below that root).
    """
    root = os.path.abspath(root)
    path = os.path.join(root, *parts)
    if not is_inside(path, root):
        raise LmpError("outside_root", status=403)
    real = _real_path(path)
    if not any(is_inside(real, base) for base in (_real_path(root), *links)):
        raise LmpError("outside_root", status=403)
    return path


def _real_path(path):
    """os.path.realpath without the prefix that Windows leaves on when the folder is created at that very moment."""
    path = os.path.realpath(path)
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path.removeprefix("\\\\?\\")


def in_folder(folder, other):
    """Is a folder below a root, "a/b", the other one or somewhere in it? Windows does not tell letter cases apart."""
    return os.path.normcase(folder + "/").startswith(os.path.normcase(other + "/"))


def folder_after(folder, old, new):
    """What a folder below a root is called after `old` got the name `new`. Only `old` and what is in it change."""
    return new + folder[len(old):] if in_folder(folder, old) else folder


def as_on_disk(folder, root):
    """A folder below a root in the spelling of the disk: Windows opens it in any letter case."""
    real, real_root = _real_path(folder), _real_path(root)
    if is_inside(real, real_root):
        spelled = os.path.normpath(os.path.join(root, os.path.relpath(real, real_root)))
        if path_key(spelled) == path_key(folder):
            return spelled
    return folder  # it goes through a folder link


def check_new_path(path):
    if os.name == "nt" and len(os.path.abspath(path)) > MAX_WINDOWS_PATH:
        raise LmpError("path_too_long", params={"length": len(os.path.abspath(path)), "max": MAX_WINDOWS_PATH})
    return path


def is_model_file(name):
    return os.path.splitext(name)[1].lower() in MODEL_EXTS


def no_overwrite_rename(src, dst):
    """Rename that never replaces an existing file, on every platform."""
    exists = LmpError("target_exists", status=409, params={"name": os.path.basename(dst)})
    if os.name == "nt" or _is_other_case(src, dst):
        try:
            os.rename(src, dst)
        except FileExistsError:
            raise exists from None
        return
    try:
        os.link(src, dst, follow_symlinks=False)
    except FileExistsError:
        raise exists from None
    except OSError:
        # The file system has no hard links.
        if os.path.lexists(dst):
            raise exists from None
        os.rename(src, dst)
        return
    try:
        os.unlink(src)
    except OSError:
        os.unlink(dst)
        raise


def _is_other_case(src, dst):
    """Do both names mean one directory entry, on a file system that ignores upper and lower case?

    A second hard link has an entry of its own: renaming onto it would do nothing and report success.
    """
    return os.path.lexists(dst) and os.path.samefile(src, dst) \
        and os.path.basename(dst) not in os.listdir(os.path.dirname(dst) or ".")


# ---------------------------------------------------------------- media

def sniff_media(head):
    """File extension from the first 32 bytes, or None. SVG and unknown data are never accepted."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "avif"
        if brand in (b"heic", b"heix", b"hevc", b"mif1", b"msf1"):
            return None
        return "mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    return None


def media_kind(path):
    return "video" if os.path.splitext(path)[1].lower().lstrip(".") in VIDEO_EXTS else "image"


# ---------------------------------------------------------------- locks, time

class LockTable:
    """One asyncio lock per path without its extension: x.safetensors and x.ckpt share x.json and the cover.

    Hold it across every read-merge-write of files that belong to a model.
    Not re-entrant: only the outermost operation takes the lock. Library and sidecar functions never do.
    """

    def __init__(self):
        self._locks = weakref.WeakValueDictionary()

    @asynccontextmanager
    async def hold(self, *paths):
        locks = []
        for key in sorted({path_key(os.path.splitext(p)[0]) for p in paths}):
            lock = self._locks.get(key)
            if lock is None:
                lock = self._locks[key] = asyncio.Lock()
            locks.append(lock)
        held = []
        try:
            for lock in locks:
                await lock.acquire()
                held.append(lock)
            yield
        finally:
            for lock in reversed(held):
                lock.release()


class Places:
    """Files and folders that somebody works on at the moment. Not re-entrant."""

    def __init__(self):
        self._taken = {}  # asyncio.Event -> the places that somebody has until then

    @asynccontextmanager
    async def alone(self, paths):
        """Wait for the others in these places, and let later ones wait. One place can be in another one.

        The index follows the disk a little later. Meanwhile a file must not get another path together with its folder:
        nobody would know what became of it. Taken before the locks of the library.
        paths() is asked again after every wait: what waited for may have got another name.
        """
        while True:
            places = [path_key(path) + os.sep for path in paths()]
            running = next((event for event, taken in self._taken.items() if _overlap(places, taken)), None)
            if not running:
                break
            await running.wait()
        ended = asyncio.Event()
        self._taken[ended] = places
        try:
            yield
        finally:
            del self._taken[ended]
            ended.set()


def _overlap(places, others):
    """Is one of the places another one, or in it? All end with a separator."""
    return any(place.startswith(other) or other.startswith(place) for place in places for other in others)


class InstanceLock:
    """Keeps a second ComfyUI from writing to the same data folder."""

    def __init__(self, path):
        self.path = Path(path)
        self._file = None

    def acquire(self):
        if self._file is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+b")
        try:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self._file = f
        return True

    def release(self):
        if self._file is not None:
            self._file.close()
            self._file = None


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")
