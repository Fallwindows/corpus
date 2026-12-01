"""Helpers shared by the integration tests (imported as a top-level module)."""
import asyncio
import secrets
import time

from corpus.common.ids import bucket_of

COMPARER = {"classify": "classify_exact", "bbox": "bbox_iou", "segment": "segment_overlap",
            "freeform": "freeform_exact"}


async def until(cond, timeout: float = 40.0, interval: float = 0.15, what: str = "condition"):
    t0 = time.monotonic()
    last = None
    while True:
        r = cond()
        if asyncio.iscoroutine(r):
            r = await r
        if r:
            return r
        last = r
        if time.monotonic() - t0 > timeout:
            raise AssertionError(f"timed out after {timeout}s waiting for {what} (last={last!r})")
        await asyncio.sleep(interval)


def sha_in_bucket(bucket: int) -> str:
    return f"{bucket:03x}" + secrets.token_hex(32)[3:]
