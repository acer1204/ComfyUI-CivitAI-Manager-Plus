"""Small pictures for the card wall: 450 px wide WebP files, made once and kept in a cache folder."""

import asyncio
import hashlib
import io
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

from .util import VIDEO_EXTS, media_kind, path_key, sniff_media, write_bytes_atomic

log = logging.getLogger("lora_manager_plus")

WIDTH = 450
SMALL_ENOUGH = 200 * 1024
MAX_PIXELS = 100_000_000  # needs up to 800 MB; Pillow has a limit too, but other nodes switch it off
SWEEP_MIN_AGE = 3600


class Thumbs:
    def __init__(self, cache_dir, workers=4):
        self.cache_dir = os.fspath(cache_dir)
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="lmp-thumb")
        self._jobs = {}

    async def cover(self, src_path):
        """Path of a small file that shows src_path; src_path itself when no thumb can be made of an image."""
        loop = asyncio.get_running_loop()
        fallback = src_path if media_kind(src_path) == "image" else None
        try:
            stat = await loop.run_in_executor(self._pool, os.stat, src_path)
        except OSError:
            return None
        if fallback and stat.st_size <= SMALL_ENOUGH:
            return src_path
        target = os.path.join(self.cache_dir, thumb_name(src_path, stat.st_size, stat.st_mtime_ns))
        job = self._jobs.get(target)
        if job is None:
            job = self._jobs[target] = loop.run_in_executor(self._pool, _make_once, src_path, target)
            job.add_done_callback(lambda _: self._jobs.pop(target, None))
        # One caller that goes away must not cancel the job of the others.
        return target if await asyncio.shield(job) else fallback

    async def make(self, src, dst):
        """Write a 450 px WebP of an image or of the first frame of a video. False when that fails."""
        return await asyncio.get_running_loop().run_in_executor(self._pool, _make, src, dst)

    async def sweep(self, keep):
        """Delete thumbs whose source is not in `keep` (paths of all previews in use)."""
        await asyncio.get_running_loop().run_in_executor(self._pool, _sweep, self.cache_dir, set(keep))

    def close(self):
        self._pool.shutdown(wait=False, cancel_futures=True)


def thumb_name(path, size, mtime_ns):
    return hashlib.sha1(f"{path_key(path)}|{size}|{mtime_ns}".encode("utf-8", "surrogatepass")).hexdigest()[:24] + ".webp"


def _make_once(src, dst):
    return os.path.exists(dst) or _make(src, dst)


def _make(src, dst):
    try:
        with open(src, "rb") as f:
            kind = sniff_media(f.read(32))
        if kind is None:
            return False
        picture = _first_frame(src) if kind in VIDEO_EXTS else _open_image(src)
        if picture.width > WIDTH:
            height = max(1, round(picture.height * WIDTH / picture.width))
            picture = picture.resize((WIDTH, height), reducing_gap=2.0)
        out = io.BytesIO()
        picture.save(out, "WEBP", quality=80, method=2)
        write_bytes_atomic(dst, out.getvalue())
        return True
    except Exception as error:  # Pillow and PyAV raise many types for damaged files; both may be missing
        log.warning("no thumbnail for %s: %s", src, error)
        return False


def _open_image(src):
    from PIL import Image, ImageOps

    with Image.open(src) as image:
        image.draft("RGB", (WIDTH * 2, WIDTH * 2))
        if image.width * image.height > MAX_PIXELS:
            raise ValueError("too many pixels")
        factor = min(image.size) // (WIDTH * 2)
        if factor > 1 and image.mode in ("RGB", "RGBA", "L"):
            image = image.reduce(factor)  # each of the next steps makes a copy
        image = ImageOps.exif_transpose(image)
        return image.convert("RGBA" if image.has_transparency_data else "RGB")


def _first_frame(src):
    import av

    with av.open(src) as container:
        return next(container.decode(video=0)).to_image()


def _sweep(folder, sources):
    oldest = time.time() - SWEEP_MIN_AGE  # a fresh one may belong to a preview set after the caller looked
    try:
        with os.scandir(folder) as entries:
            found = [entry for entry in entries if entry.stat().st_mtime < oldest]
    except OSError:
        return
    if not found:
        return
    keep = set()
    for path in sources:
        try:
            stat = os.stat(path)
        except OSError:
            continue
        keep.add(thumb_name(path, stat.st_size, stat.st_mtime_ns))
    for entry in found:
        if entry.name not in keep:
            try:
                os.unlink(entry.path)
            except OSError:  # being sent to a browser right now
                pass
