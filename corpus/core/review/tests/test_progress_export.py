"""Progress (decisions.md #81-#82) and export jobs (#83) on a 4-shard temp cluster: bucket-by-bucket reads
from the shard that owns each bucket, no double count of a stale copy, the 30 s cache, keyset-paged
export in bucket order, job lifecycle, and an export that straddles a bucket move."""
from __future__ import annotations

import asyncio
import itertools
import json
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from corpus.common.errors import IdempotencyConflict, InvalidState, NotFound, Unavailable
from corpus.contracts.interfaces import ExportRequest, ProjectClass, ProjectConfig
from corpus.core.export import MemorySink, PgExportService
from corpus.core.progress import PgProgressService, _WORK, disagreed_classes, rate, zero_filled_days
from corpus.core.review.tests.helpers import seed_pair
from corpus.common.projects import create_project

pytestmark = pytest.mark.asyncio(loop_scope="session")
_b = itertools.count(2101)
COW = ProjectClass(id="cow", label_en="Cow", label_es="Vaca", color="#1f6feb")
CALF = ProjectClass(id="calf", label_en="Calf", label_es="Becerro", color="#e4572e")


def nb() -> int:
    return next(_b) % 4096


async def new_project(env, vendor: str | None = None, name: str = "prog", **kw) -> ProjectConfig:
    p = ProjectConfig(project_id=uuid.uuid4(), name=name, schema_id="freeform", schema_version=1,
                      comparer="freeform_exact", vendor=vendor, **kw)
    await create_project(env.pools.identity, p)
    return p


async def put_tasks(env, project, bucket: int, state: str, n: int = 1, *, kind: str = "label",
                    labeled_at: datetime | None = None, payload=None, worker=None, approved_extra=None):
    """n work tasks of `state` (with a label when beyond queued) in one bucket; returns task ids."""
    pool = await env.pools.shard(await env.router.shard_for_bucket(bucket))
    ids = []
    async with pool.acquire() as c, c.transaction():
        for _ in range(n):
            asset, task, label = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, "
                            "width, height) VALUES ($1,$2,$3,$4,'k','image',1,64,48)", asset,
                            f"{bucket:03x}{uuid.uuid4().hex}{'0' * 29}", bucket, project.project_id)
            parent = None
            if kind == "double_label":
                parent = uuid.uuid4()
                await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                                "VALUES ($1,$2,$3,$4,'label','approved')", parent, bucket, asset, project.project_id)
            await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id, "
                            "lease_version) VALUES ($1,$2,$3,$4,$5,$6,$7,1)", task, bucket, asset,
                            project.project_id, kind, state, parent)
            if state not in ("queued",):
                await c.execute(
                    "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
                    "lease_version, schema_id, schema_version, payload, idempotency_key, created_at) "
                    "VALUES ($1,$2,$3,$4,$5,$6,1,'freeform',1,$7,'k',COALESCE($8, now()))", label, task, bucket, asset,
                    project.project_id, worker or uuid.uuid4(), payload or {"text": "cow"}, labeled_at)
            ids.append(task)
    return ids


@pytest.fixture
def prog(env):
    clock = [0.0]
    svc = PgProgressService(env.pools, env.router, env.cluster.settings(), clock=lambda: clock[0], now=lambda: datetime.now(timezone.utc))
    svc.t = clock
    return svc


# ----------------------------------------------------------------------- pure


async def test_rate_and_zero_fill():
    assert rate(3, 4) == 0.75 and rate(0, 0) is None and rate(1, 3) == 0.3333
    d = zero_filled_days({date(2026, 12, 1): 5, date(2026, 11, 20): 9}, date(2026, 12, 2), 3)
    assert [(x.day, x.labels) for x in d] == [("2026-11-30", 0), ("2026-12-01", 5), ("2026-12-02", 0)]


async def test_disagreed_classes_boxes_tags_and_classify():
    from corpus.core.consensus.comparers import get_comparer
    a = {"boxes": [{"x": 0, "y": 0, "w": 10, "h": 10, "cls": "cow"}, {"x": 50, "y": 50, "w": 10, "h": 10, "cls": "calf"}]}
    b = {"boxes": [{"x": 0, "y": 0, "w": 10, "h": 10, "cls": "calf"}]}
    det = get_comparer("bbox_iou").explain(a, b, {})
    out = disagreed_classes(det, a, b)
    assert ("cow", "calf") in out and ("calf", "cow") in out and ("calf", None) in out    # mismatch both ways + unmatched calf
    det = get_comparer("tags_jaccard").explain({"tags": ["lame", "thin"]}, {"tags": ["lame"]}, {})
    assert disagreed_classes(det, {}, {}) == [("thin", None)]
    det = get_comparer("classify_exact").explain({"cls": "cow"}, {"cls": "calf"}, {})
    assert sorted(disagreed_classes(det, {}, {})) == [("calf", "cow"), ("cow", "calf")]


# ----------------------------------------------------------------------- progress


async def test_progress_counts_rates_days_vendor_grouping(env, prog):
    v = f"Vendor-{uuid.uuid4().hex[:6]}"
    p1, p2 = await new_project(env, v, "alpha"), await new_project(env, v, "beta")
    p3 = await new_project(env, None, "loner")
    today = prog._now().date()
    # p1: spread over buckets of different shards
    for st, n in (("approved", 5), ("rejected", 1), ("disputed", 2), ("in_review", 1), ("queued", 3)):
        for bk in (nb(), nb(), nb(), nb()):
            await put_tasks(env, p1, bk, st, n)
    await put_tasks(env, p1, nb(), "approved", 4, labeled_at=datetime.now(timezone.utc) - timedelta(days=1))
    await put_tasks(env, p1, nb(), "approved", 2, labeled_at=datetime.now(timezone.utc) - timedelta(days=40))
    await put_tasks(env, p1, nb(), "approved", 3, kind="double_label")
    await put_tasks(env, p2, nb(), "approved", 7)
    r = await prog.progress(days=14)
    mine = [x for x in r.vendors if x.vendor == v]
    assert len(mine) == 1
    vp = mine[0]
    assert [p.name for p in vp.projects] == ["alpha", "beta"]
    a = next(p for p in vp.projects if p.name == "alpha")
    # 4 buckets x (5,1,2,1,3) + 4 + 2 + 3 double_label (+ their 3 label parents, also work)
    assert a.tasks["approved"] == 20 + 4 + 2 + 3 + 3 and a.tasks["rejected"] == 4 and a.tasks["disputed"] == 8
    assert a.tasks["in_review"] == 4 and a.tasks["queued"] == 12 and a.tasks_total == sum(a.tasks.values())
    assert a.approval_rate == rate(32, 36) and a.assets == a.tasks_total - 3
    assert len(a.labels_per_day) == 14 and a.labels_per_day[-1].day == today.isoformat()
    # labels: everything labelled "now" (incl. queued? no: queued has no label) except one day ago and 40 days ago
    by_day = {d.day: d.labels for d in a.labels_per_day}
    assert by_day[(today - timedelta(days=1)).isoformat()] == 4
    labelled_now = 4 * (5 + 1 + 2 + 1) + 3        # last: the double_label's own label
    assert by_day[today.isoformat()] == labelled_now
    assert vp.tasks["approved"] == a.tasks["approved"] + 7 and vp.assets == a.assets + 7
    assert vp.labels_per_day[-1].labels == labelled_now + 7
    # the no-vendor group sorts last and holds the loner (0 work)
    assert r.vendors[-1].vendor is None and any(p.name == "loner" for p in r.vendors[-1].projects)
    loner = next(p for p in r.vendors[-1].projects if p.name == "loner")
    assert loner.approval_rate is None and loner.agreement_rate is None and loner.tasks_total == 0
    assert r.buckets_read == 4096 and not r.cached
    # narrowed to one project
    one = await prog.progress(project_id=p2.project_id, days=7)
    assert len(one.vendors) == 1 and one.vendors[0].projects[0].tasks["approved"] == 7 and len(one.vendors[0].projects[0].labels_per_day) == 7


async def test_progress_ignores_gold_review_recheck_and_stale_copies(env, prog):
    p = await new_project(env, None, "stale")
    b = nb()
    await put_tasks(env, p, b, "approved", 3)
    # not work: a gold task, and a copy of the bucket's rows on a shard that does not own it
    owner = await env.router.shard_for_bucket(b)
    other = next(s for s in env.pools.shard_ids() if s != owner)
    pool = await env.pools.shard(other)
    async with pool.acquire() as c, c.transaction():
        asset = uuid.uuid4()
        await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                        "VALUES ($1,$2,$3,$4,'k','image',1)", asset, f"{b:03x}{uuid.uuid4().hex}{'0' * 29}", b, p.project_id)
        for _ in range(5):          # stale rows: the other shard does not own bucket b
            await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                            "VALUES ($1,$2,$3,$4,'label','approved')", uuid.uuid4(), b, asset, p.project_id)
    owner_pool = await env.pools.shard(owner)
    async with owner_pool.acquire() as c:
        gold_asset = uuid.uuid4()
        await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, gold_answer) "
                        "VALUES ($1,$2,$3,$4,'k','image',1,'{\"text\":\"x\"}')", gold_asset,
                        f"{b:03x}{uuid.uuid4().hex}{'0' * 29}", b, p.project_id)
        await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, assigned_worker) "
                        "VALUES ($1,$2,$3,$4,'gold','approved',$5)", uuid.uuid4(), b, gold_asset, p.project_id, uuid.uuid4())
    r = await prog.progress(project_id=p.project_id)
    pp = r.vendors[0].projects[0]
    assert pp.tasks["approved"] == 3 and pp.assets == 3        # no stale rows, no gold task or gold asset


async def put_pair(env, p, bucket, pa, pb, agreed):
    pool = await env.pools.shard(await env.router.shard_for_bucket(bucket))
    asset, t1, t2, l1, l2 = (uuid.uuid4() for _ in range(5))
    async with pool.acquire() as c, c.transaction():
        await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                        "VALUES ($1,$2,$3,$4,'k','image',1)", asset, f"{bucket:03x}{uuid.uuid4().hex}{'0' * 29}", bucket, p.project_id)
        for t, k, par in ((t1, "label", None), (t2, "double_label", t1)):
            await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id) "
                            "VALUES ($1,$2,$3,$4,$5,'approved',$6)", t, bucket, asset, p.project_id, k, par)
        for l, t, pl in ((l1, t1, pa), (l2, t2, pb)):
            await c.execute("INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, lease_version, "
                            "schema_id, schema_version, payload, idempotency_key) VALUES ($1,$2,$3,$4,$5,$6,1,'bbox',1,$7,'k')",
                            l, t, bucket, asset, p.project_id, uuid.uuid4(), pl)
        await c.execute("INSERT INTO consensus_pairs (pair_id, bucket, asset_id, first_task_id, second_task_id, first_label_id, "
                        "second_label_id, first_worker_id, second_worker_id, score, agreed, comparer) "
                        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'bbox_iou@1')", uuid.uuid4(), bucket, asset, t1, t2, l1, l2,
                        uuid.uuid4(), uuid.uuid4(), 1.0 if agreed else 0.0, agreed)


async def test_progress_agreement_and_disagreed_classes(env, prog):
    p = ProjectConfig(project_id=uuid.uuid4(), name="pairs", schema_id="bbox", schema_version=1, comparer="bbox_iou",
                      vendor="Agree", classes=[COW, CALF])
    await create_project(env.pools.identity, p)
    box = lambda *cs: {"boxes": [{"x": 100 * i, "y": 0, "w": 90, "h": 90, "cls": c} for i, c in enumerate(cs)]}
    for _ in range(2):
        await put_pair(env, p, nb(), box("cow"), box("cow"), True)
    await put_pair(env, p, nb(), box("cow"), box("calf"), False)           # cross-class overlap
    await put_pair(env, p, nb(), box("cow"), box("calf"), False)
    await put_pair(env, p, nb(), box("cow", "calf"), box("cow"), False)    # a calf only one side drew
    r = await prog.progress(project_id=p.project_id)
    pp = r.vendors[0].projects[0]
    assert pp.pairs_compared == 5 and pp.agreement_rate == 0.4 and r.vendors[0].agreement_rate == 0.4
    assert pp.disagreement_sample == 3
    top = {d.class_id: d for d in pp.top_disagreements}
    assert top["cow"].count == 2 and top["cow"].with_classes == {"calf": 2}
    assert top["calf"].count == 3 and top["calf"].with_classes == {"cow": 2}
    assert [d.class_id for d in pp.top_disagreements] == ["calf", "cow"]      # most disagreed first


async def test_progress_cache_and_single_flight(env, prog):
    p = await new_project(env, None, "cache")
    r1 = await prog.progress(project_id=p.project_id)
    await put_tasks(env, p, nb(), "approved", 2)
    r2 = await prog.progress(project_id=p.project_id)
    assert r2.cached and r2.vendors[0].projects[0].tasks_total == 0         # served from the 30 s cache
    prog.t[0] += 31
    r3 = await prog.progress(project_id=p.project_id)
    assert not r3.cached and r3.vendors[0].projects[0].tasks_total == 2
    assert not r1.cached
    # a burst shares one read
    calls = 0
    orig = prog._build

    async def counting(*a, **k):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await orig(*a, **k)
    prog._build = counting
    prog.t[0] += 100
    out = await asyncio.gather(*(prog.progress(project_id=p.project_id) for _ in range(8)))
    assert calls == 1 and all(o.vendors[0].projects[0].tasks_total == 2 for o in out)


async def test_progress_unreadable_bucket_is_read_alone_and_a_dead_shard_is_a_503(env, prog):
    b = nb()
    sid = await env.router.shard_for_bucket(b)
    expected = {x: await env.router.shard_for_bucket(x) for x in range(4096)}
    snap = {s: {"owned": {x: "active" for x, y in expected.items() if y == s}, "tasks": [], "assets": [], "pairs": [], "days": []}
            for s in env.pools.shard_ids()}
    snap[sid]["owned"][b] = "incoming"       # the map names this shard, which does not hold the bucket yet
    parts, fallback = prog._take_buckets(expected, snap)
    assert fallback == [b]
    p = await new_project(env, None, "fb")
    await put_tasks(env, p, b, "approved", 2)
    from corpus.core.progress import PgProgressService as S
    pool = await env.pools.shard(sid)
    got = await S._read_one_bucket(pool, b, p.project_id, datetime.now(timezone.utc) - timedelta(days=3))
    assert sum(r["n"] for r in got["tasks"]) == 2 and all(r["bucket"] == b for r in got["tasks"])

    class Down:
        identity = env.pools.identity
        def shard_ids(self): return env.pools.shard_ids()
        async def shard(self, s): raise Unavailable("down")
    svc = PgProgressService(Down(), env.router, env.cluster.settings())
    with pytest.raises(Unavailable):
        await svc.progress()


# ----------------------------------------------------------------------- export jobs


def svc_for(env, **kw):
    sinks: list[MemorySink] = []

    def factory(_p, _j):
        sinks.append(MemorySink())
        return sinks[-1]
    published = []

    async def pub(e):
        published.append(e)
    s = PgExportService(env.pools, env.router, env.cluster.settings(), sink_factory=factory, publisher=pub,
                        page_size=kw.pop("page_size", 2), **kw)
    s.sinks, s.published = sinks, published
    return s


async def test_export_job_lifecycle_idempotency_and_rules(env):
    p = await new_project(env, None, "exp")
    admin = uuid.uuid4()
    labeler = uuid.uuid4()
    # 7 approved tasks over three buckets (page size 2 forces several pages) + states that must not export
    bks = [nb(), nb(), nb()]
    exported = []
    for bk, n in zip(bks, (4, 2, 1)):
        exported += await put_tasks(env, p, bk, "approved", n, worker=labeler)
    await put_tasks(env, p, bks[0], "disputed", 2)
    await put_tasks(env, p, bks[1], "in_review", 1)
    await put_tasks(env, p, bks[2], "queued", 2)
    s = svc_for(env)
    with pytest.raises(NotFound):
        await s.create(admin, "k0", ExportRequest(project_id=uuid.uuid4()))
    job, replay = await s.create(admin, "k1", ExportRequest(project_id=p.project_id))
    assert not replay and job.status == "queued" and job.export_version == 1
    again, replay = await s.create(admin, "k1", ExportRequest(project_id=p.project_id))
    assert replay and again.job_id == job.job_id
    with pytest.raises(InvalidState):                       # another job of the project while active
        await s.create(admin, "k2", ExportRequest(project_id=p.project_id))
    with pytest.raises(IdempotencyConflict):
        await s.create(admin, "k1", ExportRequest(project_id=(await new_project(env, None, "other")).project_id))
    await s.wait(job.job_id)
    done = await s.get(job.job_id)
    assert done.status == "done" and done.rows == 7 and done.buckets_done == done.buckets_total == 4096
    assert done.download_url and "X-Amz-Signature" in done.download_url and done.file_name.endswith("-v1.jsonl")
    data = bytes(s.sinks[0].data).decode()
    assert data.endswith("\n") and s.sinks[0].finished
    lines = [json.loads(x) for x in data.splitlines()]
    assert {x["task_id"] for x in lines} == {str(t) for t in exported} and done.bytes == len(data.encode())
    # ordered by bucket, then task id; labeler id nowhere; the documented fields only
    pos = {t: bks[i] for i, ids in enumerate((exported[:4], exported[4:6], exported[6:])) for t in ids}
    order = [(pos[uuid.UUID(x["task_id"])], x["task_id"]) for x in lines]
    assert order == sorted(order)
    assert str(labeler) not in data and labeler.hex not in data
    assert set(lines[0]) == {"export_version", "project_id", "task_id", "asset", "schema_id", "schema_version", "source", "label"}
    assert lines[0]["asset"]["width"] == 64 and lines[0]["source"] == "original" and lines[0]["label"] == {"text": "cow"}
    # two runs of unchanged data are byte-identical
    j2, _ = await s.create(admin, "k3", ExportRequest(project_id=p.project_id))
    await s.wait(j2.job_id)
    assert bytes(s.sinks[1].data) == bytes(s.sinks[0].data)
    # listing: newest first, project filter; the finished event has no worker or admin id
    jobs = (await s.list(p.project_id)).jobs
    assert [j.job_id for j in jobs][:2] == [j2.job_id, job.job_id]
    ev = s.published[0]
    assert ev.event_type == "ExportFinished" and set(ev.payload) == {"job_id", "project_id", "status", "export_version", "rows", "bytes"}
    assert str(admin) not in json.dumps(ev.payload)


async def test_export_failure_and_stale_heartbeat(env):
    p = await new_project(env, None, "expfail")
    await put_tasks(env, p, nb(), "approved", 2)

    class Boom(MemorySink):
        async def write(self, data):
            raise RuntimeError("disk full")
    s = svc_for(env)
    s._sink_factory = lambda *_: Boom()
    job, _ = await s.create(uuid.uuid4(), "kf", ExportRequest(project_id=p.project_id))
    await s.wait(job.job_id)
    f = await s.get(job.job_id)
    assert f.status == "failed" and "disk full" in f.error and f.download_url is None
    assert s.published[-1].payload["status"] == "failed"
    # a new job may start once the failed one is over
    ok = svc_for(env)
    j2, _ = await ok.create(uuid.uuid4(), "kg", ExportRequest(project_id=p.project_id))
    await ok.wait(j2.job_id)
    assert (await ok.get(j2.job_id)).status == "done"
    # a running job whose process died: no heartbeat for 60 s -> failed "interrupted" on the next read
    dead = uuid.uuid4()
    await env.pools.identity.execute(
        "INSERT INTO export_jobs (job_id, project_id, requested_by, status, started_at, heartbeat_at) "
        "VALUES ($1,$2,$3,'running', now() - interval '5 minutes', now() - interval '2 minutes')",
        dead, uuid.uuid4(), uuid.uuid4())
    g = await ok.get(dead)
    assert g.status == "failed" and g.error.startswith("interrupted") and g.finished_at is not None


async def test_export_straddling_a_bucket_move_misses_and_repeats_nothing(env):
    from corpus.rebalancer import PgRebalancer, RebalancerConfig
    p = await new_project(env, None, "move")
    b = nb()
    ids = await put_tasks(env, p, b, "approved", 9)
    src = await env.router.shard_for_bucket(b)
    dst = next(s for s in env.pools.shard_ids() if s != src)
    rb = PgRebalancer(env.pools, None, None, env.cluster.settings(), config=RebalancerConfig())
    moved = asyncio.Event()

    class MovingRouter:
        """Moves bucket b to another shard right after the first page of it was read."""
        def __init__(self, inner):
            self.inner, self.reads = inner, 0
        def __getattr__(self, n):
            return getattr(self.inner, n)
        async def with_bucket(self, bucket, fn):
            out = await self.inner.with_bucket(bucket, fn)
            if bucket == b:
                self.reads += 1
                if self.reads == 1:
                    res = await rb.move_bucket_outcome(b, dst)
                    assert res.status == "cleaned", res
                    moved.set()
            return out
    s = svc_for(env, page_size=2)
    s.router = MovingRouter(env.router)
    job, _ = await s.create(uuid.uuid4(), "km", ExportRequest(project_id=p.project_id))
    await s.wait(job.job_id)
    assert moved.is_set() and (await s.get(job.job_id)).status == "done"
    assert await env.router.shard_for_bucket(b) == dst
    got = [json.loads(x)["task_id"] for x in bytes(s.sinks[0].data).decode().splitlines()]
    assert sorted(got) == sorted(str(t) for t in ids) and len(got) == len(set(got)) == 9
