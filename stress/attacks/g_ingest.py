"""Experiment G: ingest throughput (breaker wrapper; the harness's G hook passes flags corpus.ingest
does not accept, so this replaces it).

    python -m stress.attacks.g_ingest --out DIR --files 2000 --workers 1,2,4 [--concurrency 8] [--video-every 0]

For each worker count W (fresh seed => fresh hashes): upload --files synthetic files with
`corpus.ingest.synth.upload` (timed separately, not part of ingest), wait until all S3->SQS
notifications are queued, then start W `python -m corpus.ingest run --concurrency C` processes
and time until the project has --files assets on the shards (+ SQS queue empty). Records files/s
total and per worker, bytes/s, DLQ count, and the file-size distribution.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import asyncpg

REPO = Path(__file__).resolve().parents[2]
IDENTITY = "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity"


def sqs_depth(cfg, names) -> tuple[int, int]:
    from corpus.ingest.aws import client
    sqs = client("sqs", cfg)
    out = []
    for q in (names.queue, names.dlq):
        url = sqs.get_queue_url(QueueName=q)["QueueUrl"]
        a = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["ApproximateNumberOfMessages",
                                                                    "ApproximateNumberOfMessagesNotVisible"])["Attributes"]
        out.append(int(a["ApproximateNumberOfMessages"]) + int(a["ApproximateNumberOfMessagesNotVisible"]))
    return out[0], out[1]


async def asset_count(project: uuid.UUID) -> int:
    c = await asyncpg.connect(IDENTITY)
    dsns = [r["dsn"] for r in await c.fetch("SELECT dsn FROM shards WHERE state='active'")]
    await c.close()
    n = 0
    for d in dsns:
        s = await asyncpg.connect(d)
        n += await s.fetchval("SELECT count(*) FROM assets WHERE project_id=$1", project)
        await s.close()
    return n


async def run_one(a, w: int, seed: int) -> dict:
    from corpus.common.config import settings
    from corpus.common.projects import create_project
    from corpus.contracts.interfaces import ProjectConfig
    from corpus.ingest.aws import Names, setup_resources
    from corpus.ingest.synth import upload
    cfg = settings()
    names = Names(cfg)
    setup_resources(cfg)
    project = uuid.uuid5(uuid.NAMESPACE_DNS, f"breaker-ingest-{seed}")
    from stress.attacks.backlog import ensure_project
    idc = await asyncpg.connect(IDENTITY)
    await ensure_project(idc, project, 600, f"ingest-{seed}")
    await idc.close()
    t0 = time.time()
    res = await asyncio.to_thread(upload, cfg, project, a.files, video_every=a.video_every, seed=seed)
    t_up = time.time() - t0
    sizes = sorted(len_ for len_ in res.get("sizes", [])) if "sizes" in res else None
    for _ in range(120):     # all notifications visible in SQS
        q, _dlq = sqs_depth(cfg, names)
        if q >= a.files:
            break
        await asyncio.sleep(1)
    env = dict(os.environ, PYTHONPATH=str(REPO))
    procs = [subprocess.Popen([sys.executable, "-m", "corpus.ingest", "run", "--concurrency", str(a.concurrency)],
                              cwd=REPO, env=env, stdout=open(Path(a.out) / f"worker-w{w}-{i}.log", "w"),
                              stderr=subprocess.STDOUT) for i in range(w)]
    t1 = time.time()
    samples = []
    try:
        while time.time() - t1 < a.timeout:
            n = await asset_count(project)
            q, dlq = sqs_depth(cfg, names)
            samples.append((round(time.time() - t1, 1), n, q, dlq))
            if (n >= a.files and q == 0) or (a.video_every and q == 0 and len(samples) > 3 and samples[-3][2] == 0):
                break
            await asyncio.sleep(1)
    finally:
        for p in procs:
            p.send_signal(signal.SIGTERM)
        for p in procs:
            try:
                p.wait(20)
            except subprocess.TimeoutExpired:
                p.kill()
    dt = time.time() - t1
    n = samples[-1][1]
    # steady-state rate: between 10% and 90% of the files (excludes start-up and tail)
    lo = next((s for s in samples if s[1] >= 0.1 * a.files), samples[0])
    hi = next((s for s in samples if s[1] >= 0.9 * a.files), samples[-1])
    steady = (hi[1] - lo[1]) / max(1e-6, hi[0] - lo[0])
    return {"workers": w, "concurrency_per_worker": a.concurrency, "files": a.files, "ingested": n,
            "upload_s": round(t_up, 1), "bytes_uploaded": res["bytes"], "avg_file_bytes": round(res["bytes"] / a.files),
            "wall_s": round(dt, 1), "files_per_s_total": round(n / dt, 2), "files_per_s_steady": round(steady, 2),
            "files_per_s_per_worker_steady": round(steady / w, 2), "dlq": samples[-1][3],
            "messages_per_s_total": round(a.files / (samples[-1][0] or 1), 2) if a.video_every else None,
            "samples": samples}


async def amain(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    base_seed = int(time.time()) % 100000 * 10
    for k, w in enumerate(int(x) for x in a.workers.split(",")):
        r = await run_one(a, w, base_seed + k)
        print(json.dumps({x: y for x, y in r.items() if x != "samples"}), flush=True)
        results.append(r)
    (out / "ingest.json").write_text(json.dumps(results, indent=2))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--files", type=int, default=2000)
    ap.add_argument("--workers", default="1,2,4")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--video-every", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=900)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
