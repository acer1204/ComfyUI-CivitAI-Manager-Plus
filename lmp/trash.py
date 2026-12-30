"""Recycle bin. A file that Windows would destroy instead of recycle is refused before anything happens."""

import asyncio
import ctypes
import logging
import os
import shutil

from .util import LmpError

log = logging.getLogger("lora_manager_plus")

_DRIVE_FIXED = 3
_MAX_PATH = 260
_FO_DELETE = 3
_FLAGS = 0x0004 | 0x0010 | 0x0040 | 0x0400  # FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI
_ERROR_SHARING_VIOLATION = 32
_POLICIES = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
_VOLUMES = r"Software\Microsoft\Windows\CurrentVersion\Explorer\BitBucket\Volume"


def can_recycle(path, bins=None):
    """True when deleting this existing file or folder really puts it into the recycle bin. Reads the disk.

    bins: a dict in which many calls share what they find out about the bin of each folder.
    """
    if os.name != "nt":
        return _send2trash() is not None
    if _on_network(path):
        return False
    path = real_location(path)
    try:
        return not _on_network(path) and _longest(path) < _MAX_PATH and _bin_accepts(path, {} if bins is None else bins)
    except OSError:
        return False


async def to_trash(paths):
    """Move files and folders to the recycle bin. Nothing is touched when one of them cannot go there."""
    paths = list(paths)

    def job():
        for path in paths:
            if not can_recycle(path):
                raise LmpError("trash_unavailable", status=409, params={"name": os.path.basename(path)})
        recycle(paths)

    await asyncio.to_thread(job)


def recycle(paths):
    """Move paths to the recycle bin, in this order; the first one that it refuses ends the work.

    Blocks. Only for paths that can_recycle() accepted. On Windows many together take hardly longer than one.
    """
    paths = [real_location(path) for path in paths]
    if os.name == "nt":
        code = _shell_delete(paths)
    else:
        code = _send_all(paths)
    left = next(filter(os.path.lexists, paths), None)
    if left:
        name = os.path.basename(left)
        if os.name == "nt" and code == _ERROR_SHARING_VIOLATION:
            raise LmpError("file_in_use", status=409, params={"name": name})
        raise LmpError("trash_failed", f"the recycle bin refused the file (code {code})", status=500,
                       params={"name": name})


def real_location(path):
    """The path without folder links, which may lead to another drive. The last part may still be a link."""
    folder, name = os.path.split(os.path.abspath(path))
    return os.path.join(os.path.realpath(folder), name)


def _on_network(path):
    return os.path.abspath(path).startswith("\\\\")


def _send2trash():
    try:
        from send2trash import send2trash
    except ImportError:
        return None
    return send2trash


def _send_all(paths):
    send = _send2trash()
    for path in paths:
        try:
            send(path)
        except OSError as error:
            log.warning("recycle bin refused %s: %s", path, error)
            return error.errno
    return 0


# ---------------------------------------------------------------- Windows

def _shell_delete(paths):
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p), ("pTo", ctypes.c_void_p),
            ("fFlags", wintypes.WORD), ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    # A list of names that ends with an empty one: create_unicode_buffer adds the second NUL.
    names = ctypes.create_unicode_buffer("\0".join(paths) + "\0")
    operation = SHFILEOPSTRUCTW(wFunc=_FO_DELETE, pFrom=ctypes.addressof(names), fFlags=_FLAGS)
    return ctypes.WinDLL("shell32").SHFileOperationW(ctypes.byref(operation))


def _bin_accepts(path, bins):
    """The shell silently destroys what the bin of a drive does not take, so ask its settings first."""
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    if folder not in bins:
        bins[folder] = _bin_room(folder)
    return _size(path) < bins[folder]


def _bin_room(folder):
    """Bytes that the recycle bin of the drive of a folder takes; 0 when it has none."""
    kernel32 = ctypes.WinDLL("kernel32")
    mount, volume = ctypes.create_unicode_buffer(_MAX_PATH), ctypes.create_unicode_buffer(64)
    if not (kernel32.GetVolumePathNameW(ctypes.c_wchar_p(folder), mount, len(mount))
            and kernel32.GetDriveTypeW(mount) == _DRIVE_FIXED
            and kernel32.GetVolumeNameForVolumeMountPointW(mount, volume, len(volume))):
        return 0
    guid = volume.value.rstrip("\\").rpartition("Volume")[2]
    return _bin_limit(guid, mount.value)


def _bin_limit(guid, mount):
    """Bytes that the recycle bin of a volume holds; 0 when it is switched off."""
    from winreg import HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE
    if any(_registry(hive, _POLICIES, "NoRecycleFiles") for hive in (HKEY_LOCAL_MACHINE, HKEY_CURRENT_USER)) \
            or _registry(HKEY_CURRENT_USER, f"{_VOLUMES}\\{guid}", "NukeOnDelete"):
        return 0
    megabytes = _registry(HKEY_CURRENT_USER, f"{_VOLUMES}\\{guid}", "MaxCapacity")
    if megabytes is None:
        # Explorer writes its default when it first uses the drive. That is always more than 5 %.
        return shutil.disk_usage(mount).total // 20
    return megabytes * 1024 * 1024


def _registry(hive, key, name):
    import winreg
    try:
        with winreg.OpenKey(hive, key) as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except OSError:
        return None


def _longest(path):
    """Length of the longest path in a folder: with one too long the shell destroys the whole folder."""
    return max([len(path), *(len(os.path.join(folder, name)) for folder, folders, names in os.walk(path)
                             for name in (*folders, *names))])


def _size(path):
    if os.path.isdir(path) and not os.path.islink(path):
        return sum(os.lstat(os.path.join(folder, name)).st_size
                   for folder, _, names in os.walk(path) for name in names)
    return os.lstat(path).st_size
