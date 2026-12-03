"""Tiny synthetic vendor drop: KB-sized images and a few <=2 s low-res clips (ssd-budget.md).

Images are deterministic in (seed, i) so a re-run produces the same hashes (=> dedup). Videos are a
handful of distinct clips reused by hash, so every video repeat is a deliberate duplicate."""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from corpus.common.config import Settings, settings as default_settings
from corpus.ingest.aws import Names, client
from corpus.ingest.media import FFMPEG

N_CLIPS = 3
GOLD_ANSWER = {"cls": "cow"}          # a valid classify@1 payload (gold is validated at ingest)


def make_image(i: int, seed: int = 0) -> bytes:
    """~1-3 KB 96x96 JPEG, unique per (seed, i)."""
    h = hashlib.sha256(f"img:{seed}:{i}".encode()).digest()
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return _ffmpeg_image(h)
    im = Image.new("RGB", (96, 64), (h[0], h[1], h[2]))
    d = ImageDraw.Draw(im)
    for k in range(8):   # unique blocky pattern
        x, y = (h[3 + k] % 12) * 8, (h[11 + k] % 8) * 8
        d.rectangle([x, y, x + 8, y + 8], fill=(h[19 + k], h[20 + k], h[21 + k]))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=60)
    return buf.getvalue()


def _ffmpeg_image(h: bytes) -> bytes:
    color = f"0x{h[0]:02x}{h[1]:02x}{h[2]:02x}"
    return subprocess.run(
        [FFMPEG, "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=96x64", "-frames:v", "1",
         "-f", "image2pipe", "-c:v", "mjpeg", "-"], check=True, capture_output=True).stdout


_clip_cache: dict[int, bytes] = {}


def make_video(k: int) -> bytes:
    """<=2 s, 160x120, 10 fps H.264 clip number k (testsrc, ~10-20 KB). Cached per process."""
    if k in _clip_cache:
        return _clip_cache[k]
    with tempfile.TemporaryDirectory(prefix="synth-") as tmp:
        out = os.path.join(tmp, "c.mp4")
        subprocess.run(
            [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
             f"testsrc=size=160x120:rate=10:duration=2,hue=h={k * 90}", "-c:v", "libx264", "-preset",
             "ultrafast", "-crf", "35", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out],
            check=True, capture_output=True)
        data = open(out, "rb").read()
    _clip_cache[k] = data
    return data


def upload(cfg: Settings, project_id: UUID, n: int, *, gold: int = 0, video_every: int = 0,
           seed: int = 0, sidecar_gold: bool = False, workers: int = 16) -> dict:
    """Upload n files to the vendor-drop bucket (the first `gold` of them are gold items).
    Returns {"keys": [...], "bytes": total, "sha": {key: sha}}."""
    names = Names(cfg)
    s3 = client("s3", cfg)
    keys: dict[str, str] = {}

    def one(i: int) -> tuple[str, str, int]:
        is_video = video_every > 0 and i % video_every == video_every - 1 and i >= gold
        data = make_video(i // video_every % N_CLIPS) if is_video else make_image(i, seed)
        sha = hashlib.sha256(data).hexdigest()
        ext, ctype = ("mp4", "video/mp4") if is_video else ("jpg", "image/jpeg")
        key = f"{project_id}/{seed}/{i:07d}.{ext}"
        meta = {"sha256": sha, "project_id": str(project_id)}
        if i < gold:
            if sidecar_gold:
                s3.put_object(Bucket=names.vendor_bucket, Key=key + ".gold.json",
                              Body=json.dumps(GOLD_ANSWER).encode())
            else:
                meta["gold_answer"] = json.dumps(GOLD_ANSWER)
        s3.put_object(Bucket=names.vendor_bucket, Key=key, Body=data, ContentType=ctype, Metadata=meta)
        return key, sha, len(data)

    with ThreadPoolExecutor(workers) as ex:
        results = list(ex.map(one, range(n)))
    return {"keys": [r[0] for r in results], "sha": {r[0]: r[1] for r in results},
            "bytes": sum(r[2] for r in results)}
