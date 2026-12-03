"""Progress, export and bulk dry_run routes against the in-memory fakes: the contract the admin UI mirrors
(openapi.yaml, docs/contracts/export.md). The Postgres behaviour is tested in corpus/core/review/tests."""
import uuid
from datetime import date, datetime, timezone

import httpx
import pytest

from corpus.api.app import create_app
from corpus.api.fakes import make_fake_services
from corpus.common.config import Settings
from corpus.contracts.interfaces import ExportJob, ProgressReport

pytestmark = pytest.mark.asyncio(loop_scope="session")
ADMIN = str(uuid.uuid4())


def h(key=None, admin=True):
    out = {"X-Worker-Id": ADMIN}
    if admin:
        out["X-Admin"] = "1"
    if key:
        out["Idempotency-Key"] = key
    return out


@pytest.fixture
def env():
    svc = make_fake_services()
    app = create_app(Settings(), services=svc)
    return svc, httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t")


def err(r, status, code):
    assert r.status_code == status, r.text
    assert r.json()["error"]["code"] == code


async def mk_project(c, name, vendor=None):
    body = {"name": name, "schema_id": "bbox", "schema_version": 1, "status": "active", "vendor": vendor}
    r = await c.post("/v1/admin/projects", json=body, headers=h(uuid.uuid4().hex))
    assert r.status_code == 200, r.text
    return r.json()["project_id"]


async def test_progress_route(env):
    svc, c = env
    err(await c.get("/v1/admin/progress", headers=h(admin=False)), 403, "WORKER_NOT_ALLOWED")
    a, b, lone = await mk_project(c, "A", "V1"), await mk_project(c, "B", "V1"), await mk_project(c, "Lone")
    svc.progress.counts[uuid.UUID(a)] = {"approved": 8, "rejected": 2, "queued": 5}
    svc.progress.assets[uuid.UUID(a)] = 15
    svc.progress.pairs[uuid.UUID(a)] = (10, 9)
    svc.progress.days[uuid.UUID(a)] = {datetime.now(timezone.utc).date(): 4}
    r = await c.get("/v1/admin/progress?days=7", headers=h())
    assert r.status_code == 200
    rep = ProgressReport.model_validate(r.json())
    assert [v.vendor for v in rep.vendors] == ["V1", None] and rep.window_days == 7
    v1 = rep.vendors[0]
    assert v1.tasks["approved"] == 8 and v1.approval_rate == 0.8 and v1.agreement_rate == 0.9 and len(v1.labels_per_day) == 7
    assert v1.labels_per_day[-1].labels == 4
    assert [p.name for p in v1.projects] == ["A", "B"] and v1.projects[1].approval_rate is None
    one = (await c.get(f"/v1/admin/progress?project_id={lone}", headers=h())).json()
    assert [v["vendor"] for v in one["vendors"]] == [None]
    err(await c.get("/v1/admin/progress?days=0", headers=h()), 422, "INVALID_PAYLOAD")
    err(await c.get("/v1/admin/progress?days=91", headers=h()), 422, "INVALID_PAYLOAD")


async def test_export_routes_lifecycle(env):
    svc, c = env
    pid = await mk_project(c, "Exp")
    err(await c.post("/v1/admin/exports", json={"project_id": pid}, headers=h()), 400, "BAD_REQUEST")       # no key
    err(await c.post("/v1/admin/exports", json={"project_id": pid}, headers=h("k", admin=False)), 403, "WORKER_NOT_ALLOWED")
    err(await c.post("/v1/admin/exports", json={"project_id": str(uuid.uuid4())}, headers=h("k0")), 404, "NOT_FOUND")
    err(await c.post("/v1/admin/exports", json={"project_id": pid, "x": 1}, headers=h("k0")), 422, "INVALID_PAYLOAD")
    r = await c.post("/v1/admin/exports", json={"project_id": pid}, headers=h("k1"))
    assert r.status_code == 200 and "idempotent-replay" not in r.headers
    job = ExportJob.model_validate(r.json())
    assert job.status == "queued" and job.export_version == 1 and job.download_url is None
    again = await c.post("/v1/admin/exports", json={"project_id": pid}, headers=h("k1"))
    assert again.headers["Idempotent-Replay"] == "true" and again.json()["job_id"] == r.json()["job_id"]
    err(await c.post("/v1/admin/exports", json={"project_id": pid}, headers=h("k2")), 409, "INVALID_STATE")
    other = await mk_project(c, "Other")
    err(await c.post("/v1/admin/exports", json={"project_id": other}, headers=h("k1")), 409, "IDEMPOTENCY_CONFLICT")
    jid = uuid.UUID(r.json()["job_id"])
    svc.exports.advance(jid)
    run = (await c.get(f"/v1/admin/exports/{jid}", headers=h())).json()
    assert run["status"] == "running" and 0 < run["buckets_done"] < run["buckets_total"] and run["download_url"] is None
    svc.exports.advance(jid)
    done = (await c.get(f"/v1/admin/exports/{jid}", headers=h())).json()
    assert done["status"] == "done" and done["download_url"] and done["file_name"].endswith("-v1.jsonl") and done["rows"] == 20
    # a finished job frees the project; a failed one shows its error
    j2 = (await c.post("/v1/admin/exports", json={"project_id": pid}, headers=h("k3"))).json()
    svc.exports.advance(uuid.UUID(j2["job_id"]))
    svc.exports.advance(uuid.UUID(j2["job_id"]), fail="interrupted: the export process stopped")
    f = (await c.get(f"/v1/admin/exports/{j2['job_id']}", headers=h())).json()
    assert f["status"] == "failed" and f["error"].startswith("interrupted") and f["download_url"] is None
    listing = (await c.get(f"/v1/admin/exports?project_id={pid}&limit=5", headers=h())).json()["jobs"]
    assert [j["job_id"] for j in listing] == [j2["job_id"], r.json()["job_id"]]
    err(await c.get(f"/v1/admin/exports/{uuid.uuid4()}", headers=h()), 404, "NOT_FOUND")
    err(await c.get("/v1/admin/exports/not-a-uuid", headers=h()), 404, "NOT_FOUND")
    err(await c.get("/v1/admin/exports", headers=h(admin=False)), 403, "WORKER_NOT_ALLOWED")


async def test_bulk_dry_run_route(env):
    svc, c = env
    d = svc.decisions
    lab = uuid.uuid4()
    for _ in range(8):
        d.add_card("review_reject", labeler=lab)
    body = {"filter": {"kind": "review_reject", "labeler_id": str(lab)}, "choice": "uphold", "dry_run": True}
    r = await c.post("/v1/admin/decisions/bulk", json=body, headers=h())       # no Idempotency-Key, note or count
    assert r.status_code == 200
    out = r.json()
    assert out["dry_run"] is True and out["count"] == 8 and out["capped"] is False and len(out["preview"]) == 6
    assert (out["resolved"], out["replayed"], out["failed"], out["items"]) == (0, 0, 0, [])
    assert (await c.get("/v1/admin/decisions", headers=h())).json()["queue_size"] == 8        # nothing resolved
    err(await c.post("/v1/admin/decisions/bulk", json={**body, "dry_run": False}, headers=h("x")), 422, "INVALID_PAYLOAD")
    err(await c.post("/v1/admin/decisions/bulk", json={**body, "dry_run": False, "note": "n", "expected_count": 8}, headers=h()),
        400, "BAD_REQUEST")                                                    # a real run needs the key
    err(await c.post("/v1/admin/decisions/bulk", json={**body, "choice": "use_correction"}, headers=h()), 422, "INVALID_PAYLOAD")
    ok = await c.post("/v1/admin/decisions/bulk", json={**body, "dry_run": False, "note": "n", "expected_count": 8}, headers=h("b"))
    assert ok.json()["resolved"] == 8 and ok.json()["dry_run"] is False
    assert (await c.post("/v1/admin/decisions/bulk", json=body, headers=h())).json()["count"] == 0
