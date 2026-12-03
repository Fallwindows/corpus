import { readFileSync } from "node:fs";
import path from "node:path";
import { beforeEach, describe, expect, it } from "vitest";
import { ApiError } from "./api";
import { BUCKETS, FAIL_AT_MS, QUEUED_MS, RUN_MS, handleExportRoute, jobView, resetExports } from "./demo/fakeExports";
import { FAIL_EXPORT_PROJECT, PROGRESS_SEED } from "./demo/fakeProgress";
import { INITIAL, activeJob, formatBytes, isActive, phaseOf, progressPct, reduce, shouldPoll, startError, type ExportJob, type ExportUi } from "./exports";

const ex = JSON.parse(readFileSync(path.resolve(__dirname, "../../../../docs/contracts/progress-export-examples.json"), "utf8"));
const ADMIN = "00000000-0000-4000-8000-0000000000ad";
const P1 = PROGRESS_SEED[0].project_id;
const helpers = {
  idemKey: (r: Request) => r.headers.get("idempotency-key") ?? new Response(null, { status: 400 }),
  readBody: async (r: Request) => ({ ok: true as const, body: await r.json() }),
};
let T = 1_000_000_000_000;
async function post(project: string, key: string, now = T, body: unknown = { project_id: project }) {
  const res = await handleExportRoute("exportCreate", new Request("http://d/api/v1/admin/exports", { method: "POST", body: JSON.stringify(body), headers: { "Idempotency-Key": key } }), [], ADMIN, helpers, now);
  return { status: res.status, headers: res.headers, json: await res.json() };
}
async function get(id: string, now = T) {
  const res = await handleExportRoute("exportGet", new Request(`http://d/api/v1/admin/exports/${id}`), [id], ADMIN, helpers, now);
  return { status: res.status, json: await res.json() };
}
const keys = (o: object) => Object.keys(o).sort();

beforeEach(() => { T += 10 * 86_400_000; resetExports(T); });

describe("export state machine", () => {
  it("makes the key at the click and keeps it for a retry of a failed start", () => {
    let s: ExportUi = reduce(INITIAL, { type: "click", newKey: "k1" });
    expect(s).toEqual({ phase: "starting", key: "k1" });
    s = reduce(s, { type: "startFailed", error: { kind: "unavailable", message: "x" } });
    expect(s.phase).toBe("start_failed");
    s = reduce(s, { type: "click", newKey: "k2" });
    expect(s).toEqual({ phase: "starting", key: "k1" }); // the retry reuses the first key
  });
  it("makes a new key for a new export after done or failed", () => {
    expect(reduce(phaseOf(ex.export_jobs.done), { type: "click", newKey: "k9" })).toEqual({ phase: "starting", key: "k9" });
    expect(reduce(phaseOf(ex.export_jobs.failed), { type: "click", newKey: "k8" })).toEqual({ phase: "starting", key: "k8" });
  });
  it("moves queued -> running -> done, polling only while active", () => {
    let s: ExportUi = reduce(reduce(INITIAL, { type: "click", newKey: "k" }), { type: "started", job: ex.export_jobs.queued });
    expect(s.phase).toBe("active");
    expect(shouldPoll(s)).toBe(true);
    s = reduce(s, { type: "job", job: ex.export_jobs.running });
    expect(s).toMatchObject({ phase: "active", job: { status: "running" } });
    s = reduce(s, { type: "job", job: ex.export_jobs.done });
    expect(s.phase).toBe("done");
    expect(shouldPoll(s)).toBe(false);
  });
  it("ends in failed with the error", () => {
    const s = reduce(phaseOf(ex.export_jobs.running), { type: "job", job: ex.export_jobs.failed });
    expect(s).toMatchObject({ phase: "failed", job: { error: "interrupted: the export process stopped" } });
  });
  it("counts poll errors while active and resets them with the next good answer", () => {
    let s = reduce(phaseOf(ex.export_jobs.running), { type: "pollFailed" });
    s = reduce(s, { type: "pollFailed" });
    expect(s).toMatchObject({ pollErrors: 2 });
    expect(reduce(s, { type: "job", job: ex.export_jobs.running })).toMatchObject({ pollErrors: 0 });
    expect(reduce(INITIAL, { type: "pollFailed" })).toBe(INITIAL);
  });
  it("ignores a late poll while a click is in flight", () => {
    const s = reduce(INITIAL, { type: "click", newKey: "k" });
    expect(reduce(s, { type: "job", job: ex.export_jobs.done })).toBe(s);
  });
  it("reads progress, sizes and the active job", () => {
    expect(progressPct(ex.export_jobs.running)).toBe(25);
    expect(progressPct(ex.export_jobs.done)).toBe(100);
    expect(progressPct(ex.export_jobs.queued)).toBe(0);
    expect(formatBytes(999)).toBe("999 B");
    expect(formatBytes(168_000)).toBe("168 KB");
    expect(formatBytes(2_400_000)).toBe("2.4 MB");
    expect(isActive(ex.export_jobs.queued)).toBe(true);
    expect(activeJob([ex.export_jobs.done, ex.export_jobs.running])?.status).toBe("running");
    expect(activeJob([ex.export_jobs.done])).toBeUndefined();
  });
  it("maps start errors: 409 means attach to the active job", () => {
    expect(startError(new ApiError(409, "INVALID_STATE", "another export")).active).toBe(true);
    expect(startError(new ApiError(404, "NOT_FOUND", "project")).kind).toBe("notFound");
    expect(startError(new ApiError(503, "UNAVAILABLE", "x")).kind).toBe("unavailable");
    expect(startError(new ApiError(0, "NETWORK", "x")).kind).toBe("unavailable");
    expect(startError(new ApiError(422, "INVALID_PAYLOAD", "x"))).toMatchObject({ kind: "other", active: false });
  });
});

describe("demo export API (same rules as the contract)", () => {
  it("creates a queued job with the contract's keys", async () => {
    const r = await post(P1, "a");
    expect(r.status).toBe(200);
    expect(r.json.status).toBe("queued");
    expect(keys(r.json)).toEqual(keys(ex.export_jobs.queued));
  });
  it("replays the same key and body (Idempotent-Replay) and refuses the key with another body", async () => {
    const a = await post(P1, "same");
    const b = await post(P1, "same", T + 100);
    expect(b.headers.get("idempotent-replay")).toBe("true");
    expect(b.json.job_id).toBe(a.json.job_id);
    expect((await post(PROGRESS_SEED[1].project_id, "same")).json.error.code).toBe("IDEMPOTENCY_CONFLICT");
  });
  it("answers 409 INVALID_STATE while another job of the project is active, 404 for an unknown project, 422 for a bad body", async () => {
    await post(P1, "one");
    const second = await post(P1, "two", T + 50);
    expect(second.status).toBe(409);
    expect(second.json.error.code).toBe("INVALID_STATE");
    expect((await post(PROGRESS_SEED[1].project_id, "other-project")).status).toBe(200); // another project is free
    expect((await post("00000000-0000-4000-8000-0000000000ff", "x")).status).toBe(404);
    expect((await post(P1, "y", T, { project_id: "nope" })).status).toBe(422);
    // after it finishes a new export is allowed again
    expect((await post(P1, "three", T + QUEUED_MS + RUN_MS + 1)).status).toBe(200);
  });
  it("advances queued -> running (buckets climbing) -> done in about 5 s, with a download link only when done", async () => {
    const id = (await post(P1, "t")).json.job_id;
    expect((await get(id, T + 200)).json.status).toBe("queued");
    const a = (await get(id, T + QUEUED_MS + 1000)).json;
    const b = (await get(id, T + QUEUED_MS + 3000)).json;
    expect(a).toMatchObject({ status: "running", buckets_total: BUCKETS });
    expect(b.buckets_done).toBeGreaterThan(a.buckets_done);
    expect(keys(a)).toEqual(keys(ex.export_jobs.running));
    expect(a.download_url).toBeUndefined();
    const done = (await get(id, T + QUEUED_MS + RUN_MS + 10)).json;
    expect(done.status).toBe("done");
    expect(keys(done)).toEqual(keys(ex.export_jobs.done));
    expect(done.buckets_done).toBe(BUCKETS);
    expect(done.download_url).toMatch(/^data:/);
  });
  it("makes a valid JSONL of export_version 1 lines with no worker ids", async () => {
    const id = (await post(P1, "f")).json.job_id;
    const done = (await get(id, T + 6000)).json;
    const text = decodeURIComponent(done.download_url.split(",").slice(1).join(","));
    expect(text.endsWith("\n")).toBe(true);
    const lines = text.trimEnd().split("\n").map((l) => JSON.parse(l));
    expect(lines).toHaveLength(done.rows);
    expect(done.bytes).toBe(new TextEncoder().encode(text).length);
    for (const l of lines) {
      expect(keys(l)).toEqual(keys(ex.export_line));
      expect(l.export_version).toBe(1);
      expect(keys(l.asset)).toEqual(keys(ex.export_line.asset));
    }
    expect(text).not.toMatch(/worker|labeler|reviewer|admin/i);
  });
  it("fails for the special project, and shows the contract's failed keys", async () => {
    const id = (await post(FAIL_EXPORT_PROJECT, "bad")).json.job_id;
    expect((await get(id, T + FAIL_AT_MS - 100)).json.status).toBe("running");
    const f = (await get(id, T + FAIL_AT_MS + 10)).json;
    expect(f.status).toBe("failed");
    expect(f.error).toMatch(/^interrupted/);
    expect(keys(f)).toEqual(keys(ex.export_jobs.failed));
    expect(f.download_url).toBeUndefined();
  });
  it("lists the project's jobs newest first and gives a fresh 15 minute link on every read", async () => {
    const id = (await post(P1, "l")).json.job_id;
    const res = await handleExportRoute("exportList", new Request(`http://d/api/v1/admin/exports?project_id=${P1}&limit=5`), [], ADMIN, helpers, T + 10);
    const jobs: ExportJob[] = (await res.json()).jobs;
    expect(jobs[0].job_id).toBe(id);
    expect(jobs.length).toBeGreaterThanOrEqual(2); // plus the seeded finished export
    expect(jobs.every((j) => j.project_id === P1)).toBe(true);
    const a = jobView({ job_id: id, project_id: P1, createdMs: T }, T + 6000);
    const b = jobView({ job_id: id, project_id: P1, createdMs: T }, T + 7000);
    expect(Date.parse(b.download_expires_at!) - Date.parse(a.download_expires_at!)).toBe(1000);
    expect(Date.parse(a.download_expires_at!) - (T + 6000)).toBe(15 * 60_000);
    expect((await get("00000000-0000-4000-8000-0000000000ff")).status).toBe(404);
  });
});
