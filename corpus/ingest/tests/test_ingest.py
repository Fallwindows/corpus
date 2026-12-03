from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid

import pytest

from corpus.common.ids import bucket_of
from corpus.ingest import Outcome
from corpus.ingest.aws import client
from corpus.ingest.synth import GOLD_ANSWER, make_image, make_video, upload
from corpus.ingest.tests.conftest import msg

pytestmark = pytest.mark.asyncio(loop_scope="session")


def put(env, key, data, *, sha=None, project=None, ctype="image/jpeg", extra=None):
    meta = {"sha256": sha or hashlib.sha256(data).hexdigest(), "project_id": str(project or env.project)}
    meta.update(extra or {})
    client("s3", env.cfg).put_object(Bucket=env.res["vendor_bucket"], Key=key, Body=data,
                                     ContentType=ctype, Metadata=meta)
    return msg(env.res["vendor_bucket"], key)


def dlq_bodies(env) -> list[dict]:
    sqs = client("sqs", env.cfg)
    out = []
    for _ in range(3):
        r = sqs.receive_message(QueueUrl=env.res["dlq_url"], MaxNumberOfMessages=10, WaitTimeSeconds=0,
                                VisibilityTimeout=0)
        out += [json.loads(m["Body"]) for m in r.get("Messages", [])]
    seen, uniq = set(), []
    for b in out:   # visibility 0 => redelivered across polls
        k = json.dumps(b, sort_keys=True)
        if k not in seen:
            seen.add(k)
            uniq.append(b)
    return uniq


async def counts(env, sha):
    a = await env.rows("SELECT * FROM assets WHERE sha256=$1", sha)
    t = await env.rows("SELECT * FROM tasks WHERE asset_id = ANY($1::uuid[])", [r["asset_id"] for r in a])
    ev = await env.rows("SELECT event_type FROM outbox WHERE aggregate_id = ANY($1::uuid[])",
                        [r["asset_id"] for r in a] + [r["task_id"] for r in t])
    return a, t, [e["event_type"] for e in ev]


async def test_happy_image_and_video(env):
    s3 = client("s3", env.cfg)
    img, vid = make_image(1), make_video(0)
    m1 = put(env, "a/img.jpg", img)
    m2 = put(env, "a/vid.mp4", vid, ctype="video/mp4")
    assert await env.worker.process_message(m1) == Outcome.INGESTED
    assert await env.worker.process_message(m2) == Outcome.INGESTED

    sha = hashlib.sha256(img).hexdigest()
    (a,), (t,), ev = await counts(env, sha)
    assert (a["media_type"], a["bytes"], a["width"], a["height"]) == ("image", len(img), 96, 64)
    assert a["bucket"] == bucket_of(sha) and a["s3_key"] == f"orig/{sha}" and a["gold_answer"] is None
    assert a["renditions"] == {"thumb": f"thumbs/{sha}.jpg", "work": f"work/{sha}.webp"}
    assert (t["kind"], t["state"], t["project_id"]) == ("label", "queued", env.project)
    assert sorted(ev) == ["AssetIngested", "TaskCreated"]
    orig = s3.get_object(Bucket=env.res["media_bucket"], Key=f"orig/{sha}")["Body"].read()
    assert orig == img
    thumb = s3.get_object(Bucket=env.res["media_bucket"], Key=f"thumbs/{sha}.jpg")["Body"].read()
    assert thumb[:2] == b"\xff\xd8"
    ddb = client("dynamodb", env.cfg).get_item(TableName=env.res["table"], Key={
        "sha256": {"S": sha}, "project_id": {"S": str(env.project)}})["Item"]
    assert ddb["asset_id"]["S"] == str(a["asset_id"])

    vsha = hashlib.sha256(vid).hexdigest()
    (va,), (vt,), _ = await counts(env, vsha)
    assert va["media_type"] == "video" and (va["width"], va["height"]) == (160, 120)
    assert 1500 <= va["duration_ms"] <= 2100 and vt["state"] == "queued"
    assert f"thumbs/{vsha}.jpg" in va["renditions"]["thumb"]
    assert "work" not in va["renditions"]          # work rendition: images only
    work = s3.get_object(Bucket=env.res["media_bucket"], Key=f"work/{sha}.webp")
    assert work["ContentType"] == "image/webp"
    body = work["Body"].read()
    assert body[:4] == b"RIFF" and body[8:12] == b"WEBP"


async def test_thumbnail_capped_at_320(env, tmp_path):
    import subprocess
    from corpus.ingest.media import FFMPEG
    out = tmp_path / "big.jpg"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=800x400", "-frames:v", "1",
                    str(out)], check=True)
    data = out.read_bytes()
    assert await env.worker.process_message(put(env, "big.jpg", data)) == Outcome.INGESTED
    sha = hashlib.sha256(data).hexdigest()
    th = client("s3", env.cfg).get_object(Bucket=env.res["media_bucket"], Key=f"thumbs/{sha}.jpg")["Body"].read()
    p = tmp_path / "t.jpg"
    p.write_bytes(th)
    from corpus.ingest.media import probe
    pr = await probe(str(p), "image/jpeg")
    assert (pr.width, pr.height) == (320, 160)


async def test_work_rendition_1280_long_side(env, tmp_path):
    """decisions.md #55: work/{sha}.webp, long side 1280 (never upscaled), same orientation."""
    import io
    import subprocess
    from PIL import Image
    from corpus.ingest.media import FFMPEG, work_rendition
    out = tmp_path / "wide.jpg"
    subprocess.run([FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=2000x1000",
                    "-frames:v", "1", str(out)], check=True)
    data = out.read_bytes()
    assert await env.worker.process_message(put(env, "wide.jpg", data)) == Outcome.INGESTED
    sha = hashlib.sha256(data).hexdigest()
    (a,), _, _ = await counts(env, sha)
    assert (a["width"], a["height"]) == (2000, 1000)
    assert a["renditions"]["work"] == f"work/{sha}.webp"
    w = client("s3", env.cfg).get_object(Bucket=env.res["media_bucket"],
                                         Key=f"work/{sha}.webp")["Body"].read()
    with Image.open(io.BytesIO(w)) as im:
        assert im.format == "WEBP" and im.size == (1280, 640)
    # tall and small inputs: long side capped / never upscaled
    tall, small = tmp_path / "tall.png", tmp_path / "small.png"
    Image.new("RGB", (900, 3000), (10, 120, 30)).save(tall)
    Image.new("RGB", (96, 64), (10, 120, 30)).save(small)
    assert await work_rendition(str(tall), str(tmp_path / "t.webp"))
    assert await work_rendition(str(small), str(tmp_path / "s.webp"))
    with Image.open(tmp_path / "t.webp") as im:
        assert im.size == (384, 1280)
    with Image.open(tmp_path / "s.webp") as im:
        assert im.size == (96, 64)
    # undecodable input: no rendition, no exception
    junk = tmp_path / "junk.bin"
    junk.write_bytes(b"not an image")
    assert not await work_rendition(str(junk), str(tmp_path / "j.webp"))


async def test_duplicate_upload_one_asset_one_task(env):
    data = make_image(7)
    assert await env.worker.process_message(put(env, "d/one.jpg", data)) == Outcome.INGESTED
    assert await env.worker.process_message(put(env, "d/two.jpg", data)) == Outcome.DUPLICATE
    a, t, ev = await counts(env, hashlib.sha256(data).hexdigest())
    assert len(a) == 1 and len(t) == 1 and sorted(ev) == ["AssetIngested", "TaskCreated"]


async def test_same_project_scoping_other_project_gets_own_asset(env):
    from corpus.common.projects import create_project
    from corpus.contracts.interfaces import ProjectConfig
    p2 = uuid.uuid4()
    await create_project(env.pools.identity, ProjectConfig(project_id=p2, name="p2", schema_id="classify",
                                                           schema_version=1))
    data = make_image(8)
    await env.worker.process_message(put(env, "p1.jpg", data))
    await env.worker.process_message(put(env, "p2.jpg", data, project=p2))
    a, t, _ = await counts(env, hashlib.sha256(data).hexdigest())
    assert len(a) == 2 and len(t) == 2


async def test_same_message_twice_and_concurrently(env):
    data = make_image(9)
    m = put(env, "r/x.jpg", data)
    outs = await asyncio.gather(*[env.worker.process_message(m) for _ in range(6)])
    assert outs.count(Outcome.INGESTED) == 1 and outs.count(Outcome.DUPLICATE) == 5
    assert await env.worker.process_message(m) == Outcome.DUPLICATE
    a, t, ev = await counts(env, hashlib.sha256(data).hexdigest())
    assert len(a) == 1 and len(t) == 1 and sorted(ev) == ["AssetIngested", "TaskCreated"]


async def test_checksum_mismatch_goes_to_dlq(env):
    data = make_image(10)
    m = put(env, "bad.jpg", data, sha="0" * 64)
    assert await env.worker.process_message(m) == Outcome.REJECTED
    assert await env.rows("SELECT 1 FROM assets WHERE project_id=$1", env.project) == []
    bodies = dlq_bodies(env)
    assert any("checksum mismatch" in b["reason"] and b["record"]["key"] == "bad.jpg" for b in bodies)


async def test_missing_metadata_and_unknown_project_and_garbage_dlq(env):
    s3 = client("s3", env.cfg)
    s3.put_object(Bucket=env.res["vendor_bucket"], Key="nometa.jpg", Body=b"x")
    assert await env.worker.process_message(msg(env.res["vendor_bucket"], "nometa.jpg")) == Outcome.REJECTED
    data = make_image(11)
    m = put(env, "unk.jpg", data, project=uuid.uuid4())
    assert await env.worker.process_message(m) == Outcome.REJECTED
    junk = b"not an image"
    assert await env.worker.process_message(put(env, "junk.jpg", junk)) == Outcome.REJECTED
    assert len(dlq_bodies(env)) == 3


async def test_gold_manifest_metadata_and_sidecar_no_task(env):
    s3 = client("s3", env.cfg)
    d1, d2 = make_image(20), make_image(21)
    m1 = put(env, "g/1.jpg", d1, extra={"gold_answer": json.dumps(GOLD_ANSWER)})
    s3.put_object(Bucket=env.res["vendor_bucket"], Key="g/2.jpg.gold.json", Body=json.dumps({"cls": "pig"}).encode())
    m2 = put(env, "g/2.jpg", d2)
    assert await env.worker.process_message(msg(env.res["vendor_bucket"], "g/2.jpg.gold.json")) == Outcome.IGNORED
    assert await env.worker.process_message(m1) == Outcome.INGESTED
    assert await env.worker.process_message(m2) == Outcome.INGESTED
    for d, ans in ((d1, GOLD_ANSWER), (d2, {"cls": "pig"})):
        a, t, ev = await counts(env, hashlib.sha256(d).hexdigest())
        assert len(a) == 1 and a[0]["gold_answer"] == ans and t == [] and ev == ["AssetIngested"]


async def test_s3_notification_to_run_forever(env):
    """Real path: S3 event -> SQS -> run_forever. Includes dupes and one bad checksum."""
    up = upload(env.cfg, env.project, 24, gold=3, video_every=8, seed=1)
    bad = put(env, "zz-bad.jpg", make_image(999), sha="f" * 64)
    del bad
    stop = asyncio.Event()
    task = asyncio.create_task(env.worker.run_forever(stop))
    sqs = client("sqs", env.cfg)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        attrs = sqs.get_queue_attributes(QueueUrl=env.res["queue_url"], AttributeNames=["All"])["Attributes"]
        pending = int(attrs["ApproximateNumberOfMessages"]) + int(attrs["ApproximateNumberOfMessagesNotVisible"])
        if pending == 0 and env.worker.stats["ingested"] + env.worker.stats["duplicate"] >= 24:
            break
        await asyncio.sleep(0.5)
    stop.set()
    await task
    shas = set(up["sha"].values())
    assets = await env.rows("SELECT * FROM assets WHERE project_id=$1", env.project)
    assert {a["sha256"] for a in assets} == shas
    tasks = await env.rows("SELECT * FROM tasks WHERE project_id=$1", env.project)
    assert len(tasks) == len(shas) - 3          # gold assets get no task
    assert sum(1 for a in assets if a["gold_answer"] is not None) == 3
    assert env.worker.stats["rejected"] == 1
    assert any("checksum" in b["reason"] for b in dlq_bodies(env))


async def test_throughput(env):
    """Fresh ingest of small JPEGs (~1 KB). Prints files/s per concurrency (experiment G)."""
    from corpus.ingest import IngestWorker
    n = 120
    for conc, sidecar in ((1, True), (8, True), (16, True), (16, False)):
        up = upload(env.cfg, env.project, n, seed=1000 + conc * 2 + sidecar)
        msgs = [msg(env.res["vendor_bucket"], k) for k in up["keys"]]
        w = IngestWorker(env.pools, env.router, env.cfg, concurrency=conc, gold_sidecar=sidecar)
        sem = asyncio.Semaphore(conc)

        async def one(m):
            async with sem:
                return await w.process_message(m)
        t0 = time.perf_counter()
        outs = await asyncio.gather(*[one(m) for m in msgs])
        dt = time.perf_counter() - t0
        assert outs.count(Outcome.INGESTED) == n
        print(f"THROUGHPUT concurrency={conc} gold_sidecar_lookup={sidecar}: {n / dt:.1f} files/s "
              f"({n} files, {dt:.2f}s, {up['bytes'] / n:.0f} B/file)")
        assert up["bytes"] / n < 50_000


async def test_admin_gold_upload_end_to_end(env):
    """decisions.md #51: the gold-upload route writes the .gold.json sidecar first and returns a
    presigned PUT signing sha256 + project_id; a PUT with exactly the returned headers is
    ingested as a gold asset (no label task)."""
    import httpx
    from corpus.contracts.interfaces import GoldUploadRequest
    from corpus.core.projects import PgProjectService
    svc = PgProjectService(env.pools, env.cfg)
    data = make_image(31)
    sha = hashlib.sha256(data).hexdigest()
    t = await svc.gold_upload(env.project, GoldUploadRequest(
        filename="cow.JPG", content_type="image/jpeg", sha256=sha, gold_answer={"cls": "cow"}))
    assert t.key == f"gold/{env.project}/{sha}.jpg"
    assert t.headers == {"Content-Type": "image/jpeg", "x-amz-meta-sha256": sha,
                         "x-amz-meta-project_id": str(env.project)}
    side = client("s3", env.cfg).get_object(Bucket=env.res["vendor_bucket"],
                                            Key=t.key + ".gold.json")["Body"].read()
    assert json.loads(side) == {"cls": "cow"}
    async with httpx.AsyncClient() as h:
        # (LocalStack does not enforce the signed headers; S3 does: 403 without them)
        r = await h.put(t.upload_url, content=data, headers=t.headers)
        assert r.status_code == 200, r.text
    assert await env.worker.process_message(msg(env.res["vendor_bucket"], t.key)) == Outcome.INGESTED
    (a,), tasks, _ = await counts(env, sha)
    assert a["gold_answer"] == {"cls": "cow"} and tasks == []
