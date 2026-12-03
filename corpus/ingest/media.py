"""ffprobe / ffmpeg helpers (asyncio subprocesses; binaries from /opt/homebrew/bin or PATH)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
from dataclasses import dataclass

THUMB_MAX = 320
_PATHS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")


def _bin(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    for d in _PATHS:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return name


FFPROBE = _bin("ffprobe")
FFMPEG = _bin("ffmpeg")


class MediaError(Exception):
    """Permanent: the file is not decodable media."""


@dataclass
class Probe:
    media_type: str            # image | video | other
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None


async def _run(*argv: str, timeout: float = 60.0) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out, err


async def probe(path: str, content_type: str | None) -> Probe:
    declared = (content_type or "").split("/")[0].lower()
    rc, out, err = await _run(FFPROBE, "-v", "error", "-print_format", "json",
                              "-show_format", "-show_streams", path)
    info: dict = {}
    if rc == 0:
        try:
            info = json.loads(out)
        except ValueError:
            info = {}
    vstreams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
    if rc != 0 or not vstreams:
        if declared in ("image", "video"):
            raise MediaError(f"ffprobe failed for declared {declared}: {err.decode(errors='replace')[:200]}")
        return Probe("other")
    v = vstreams[0]
    fmt = (info.get("format") or {}).get("format_name", "")
    if declared in ("image", "video"):
        mtype = declared
    elif "image2" in fmt or "_pipe" in fmt:
        mtype = "image"
    else:
        mtype = "video"
    dur = None
    if mtype == "video":
        try:
            dur = int(float((info.get("format") or {}).get("duration") or v.get("duration")) * 1000)
        except (TypeError, ValueError):
            dur = None
    return Probe(mtype, v.get("width"), v.get("height"), dur)


async def thumbnail(src: str, dst: str) -> None:
    """JPEG, longest side <= 320 px, first frame (images and videos)."""
    vf = (f"scale='if(gt(iw,ih),min({THUMB_MAX},iw),-2)':'if(gt(iw,ih),-2,min({THUMB_MAX},ih))',"
          "format=yuvj420p")
    rc, _, err = await _run(FFMPEG, "-v", "error", "-y", "-i", src, "-frames:v", "1",
                            "-vf", vf, "-q:v", "6", dst)
    if rc != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
        raise MediaError(f"ffmpeg thumbnail failed: {err.decode(errors='replace')[:200]}")


WORK_MAX = 1280
WORK_QUALITY = 80


def _work_pillow(src: str, dst: str, max_side: int, quality: int) -> None:
    from PIL import Image   # optional dependency (pyproject: pillow); ImportError -> ffmpeg
    with Image.open(src) as im:
        im.seek(0)
        # No EXIF transpose: the stored width/height come from ffprobe (raw pixel grid), and boxes
        # are drawn in that grid, so the work image keeps the same orientation.
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        w, h = im.size
        scale = min(1.0, max_side / max(w, h))          # never upscale
        if scale < 1.0:
            im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                           Image.Resampling.LANCZOS)
        im.save(dst, "WEBP", quality=quality, method=4)


async def work_rendition(src: str, dst: str, max_side: int = WORK_MAX,
                         quality: int = WORK_QUALITY) -> bool:
    """The phone-sized work image (decisions.md #55): WebP, long side <= max_side (never upscaled),
    quality 80. Pillow first, then ffmpeg's libwebp encoder. Returns False when neither can make
    it (the lease then falls back to the original); never raises for undecodable input."""
    try:
        await asyncio.to_thread(_work_pillow, src, dst, max_side, quality)
        if os.path.exists(dst) and os.path.getsize(dst) > 0:
            return True
    except ImportError:
        pass
    except Exception:  # noqa: BLE001 — decoder Pillow lacks (e.g. some camera formats): try ffmpeg
        pass
    vf = (f"scale='if(gt(iw,ih),min({max_side},iw),-2)':'if(gt(iw,ih),-2,min({max_side},ih))'")
    try:
        rc, _, _ = await _run(FFMPEG, "-v", "error", "-y", "-i", src, "-frames:v", "1",
                              "-vf", vf, "-c:v", "libwebp", "-quality", str(quality), dst)
    except (OSError, asyncio.TimeoutError):
        return False
    return rc == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0
