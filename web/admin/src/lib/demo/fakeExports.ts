// Demo-mode export jobs (docs/contracts/export.md): POST /v1/admin/exports, GET /v1/admin/exports/{id}, GET /v1/admin/exports.
// A job is a record of when it was made; its status is worked out from the clock on every read, so it moves
// queued (1 s) -> running (4 s, buckets_done climbing) -> done with no timers. The file is a small JSONL of export_version 1
// lines (no worker ids) behind a data: URL. The project FAIL_EXPORT_PROJECT always fails part-way.
import { FAIL_EXPORT_PROJECT, PROGRESS_SEED, type SeedProject } from "./fakeProgress";
import type { ExportJob } from "../exports";

export const BUCKETS = 4096;
export const QUEUED_MS = 1000;
export const RUN_MS = 4000;
export const FAIL_AT_MS = 3000;
export const LINK_MS = 15 * 60_000;
export const FAKE_FILE_ROWS = 60; // demo files are short on purpose

interface Rec { job_id: string; project_id: string; createdMs: number }
interface Store { jobs: Map<string, Rec>; idem: Map<string, { hash: string; jobId: string }>; n: number }
const g = globalThis as unknown as { __corpusDemoExports?: Store };
const store = (): Store => (g.__corpusDemoExports ??= { jobs: new Map(), idem: new Map(), n: 0 });

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const hex = (n: number, len: number) => n.toString(16).padStart(len, "0");
const uuidInt = (n: number) => { const h = hex(n, 32); return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`; };
const iso = (ms: number) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", "cache-control": "no-store", ...headers } });
}
const err = (status: number, code: string, message: string) => json(status, { error: { code, message } });

const seedOf = (id: string): SeedProject | undefined => PROGRESS_SEED.find((p) => p.project_id === id);
const fileRows = (p: SeedProject) => Math.min(FAKE_FILE_ROWS, p.tasks.approved ?? 0);

/** The JSONL file: one line per approved task, export_version 1, ids only for project, task and asset (never a worker). */
export function exportFile(p: SeedProject): string {
  const lines: string[] = [];
  for (let i = 0; i < fileRows(p); i++) {
    const bbox = p.schema_id === "bbox";
    lines.push(JSON.stringify({
      export_version: 1, project_id: p.project_id, task_id: uuidInt(0x7a5000 + i),
      asset: { asset_id: uuidInt(0xa55e70 + i), sha256: hex(0x9e3779b1 * (i + 1) >>> 0, 8).repeat(8), width: 1200, height: 800 },
      schema_id: p.schema_id, schema_version: p.schema_version, source: i % 9 === 8 ? "correction" : "original",
      label: bbox ? { boxes: [{ x: 0.1 + (i % 5) * 0.1, y: 0.2, w: 0.3, h: 0.4, cls: i % 3 ? "cow" : "calf" }] } : { tags: [i % 2 ? "healthy" : "thin"] },
    }));
  }
  return lines.length ? `${lines.join("\n")}\n` : "";
}

/** The job as the API shows it at time `now`. */
export function jobView(r: Rec, now: number): ExportJob {
  const p = seedOf(r.project_id);
  const el = now - r.createdMs;
  const base: ExportJob = { job_id: r.job_id, project_id: r.project_id, status: "queued", export_version: 1, created_at: iso(r.createdMs) }; // a queued job carries no progress fields (as in the contract example)
  if (el < QUEUED_MS) return base;
  const started = { ...base, started_at: iso(r.createdMs + QUEUED_MS), buckets_total: BUCKETS };
  const totalRows = p ? fileRows(p) : 0;
  const failing = r.project_id === FAIL_EXPORT_PROJECT;
  if (failing && el >= FAIL_AT_MS) {
    return { ...started, status: "failed", finished_at: iso(r.createdMs + FAIL_AT_MS), buckets_done: 300, rows: 0, bytes: 0, error: "interrupted: the export process stopped" };
  }
  if (el < QUEUED_MS + RUN_MS) {
    const done = Math.min(BUCKETS - 1, Math.floor(((el - QUEUED_MS) / RUN_MS) * BUCKETS));
    const rows = Math.floor((done / BUCKETS) * totalRows);
    return { ...started, status: "running", buckets_done: done, rows, bytes: rows * 330 };
  }
  const file = p ? exportFile(p) : "";
  return {
    ...started, status: "done", finished_at: iso(r.createdMs + QUEUED_MS + RUN_MS), buckets_done: BUCKETS, rows: totalRows,
    bytes: new TextEncoder().encode(file).length, file_name: `corpus-export-${r.project_id.slice(0, 8)}-v1.jsonl`,
    download_url: `data:application/x-ndjson;charset=utf-8,${encodeURIComponent(file)}`, download_expires_at: iso(now + LINK_MS),
  };
}

export function resetExports(now = Date.now()): void {
  const s = store();
  s.jobs.clear(); s.idem.clear(); s.n = 0;
  // history for the list: a finished export of the first project two days ago, a failed one of the last project yesterday
  const seeds: [string, number][] = [[PROGRESS_SEED[0].project_id, now - 2 * 86_400_000], [FAIL_EXPORT_PROJECT, now - 86_400_000]];
  seeds.forEach(([project_id, createdMs], i) => { const job_id = uuidInt(0xe1000 + i); s.jobs.set(job_id, { job_id, project_id, createdMs }); });
  s.n = seeds.length;
}

export interface ExportHelpers {
  idemKey: (r: Request) => string | Response;
  readBody: (r: Request) => Promise<{ ok: true; body: unknown } | { ok: false; res: Response }>;
}

export const EXPORT_ROUTES: [string, RegExp, string][] = [
  ["POST", /^\/v1\/admin\/exports$/, "exportCreate"],
  ["GET", /^\/v1\/admin\/exports$/, "exportList"],
  ["GET", /^\/v1\/admin\/exports\/([^/]+)$/, "exportGet"],
];

export async function handleExportRoute(name: string, req: Request, params: string[], admin: string, h: ExportHelpers, now = Date.now()): Promise<Response> {
  const s = store();
  if (s.jobs.size === 0 && s.n === 0) resetExports(now);
  switch (name) {
    case "exportCreate": {
      const k = h.idemKey(req);
      if (k instanceof Response) return k;
      const b = await h.readBody(req);
      if (!b.ok) return b.res;
      const o = b.body as Record<string, unknown> | null;
      if (!o || typeof o !== "object" || typeof o.project_id !== "string" || !UUID_RE.test(o.project_id) || Object.keys(o).length !== 1)
        return err(422, "INVALID_PAYLOAD", "body.project_id: Input should be a valid UUID");
      const pid = o.project_id.toLowerCase();
      const hash = JSON.stringify(["export", pid]);
      const hit = s.idem.get(`${admin}|${k}`);
      if (hit) {
        if (hit.hash !== hash) return err(409, "IDEMPOTENCY_CONFLICT", "key reused with a different request");
        return json(200, jobView(s.jobs.get(hit.jobId)!, now), { "Idempotent-Replay": "true" });
      }
      if (!seedOf(pid)) return err(404, "NOT_FOUND", `project ${pid}`);
      for (const r of s.jobs.values()) {
        const st = jobView(r, now).status;
        if (r.project_id === pid && (st === "queued" || st === "running")) return err(409, "INVALID_STATE", "another export of this project is already running");
      }
      s.n += 1;
      const rec: Rec = { job_id: uuidInt(0xe1000 + s.n), project_id: pid, createdMs: now };
      s.jobs.set(rec.job_id, rec);
      s.idem.set(`${admin}|${k}`, { hash, jobId: rec.job_id });
      return json(200, jobView(rec, now));
    }
    case "exportGet": {
      const r = s.jobs.get(params[0]);
      return r ? json(200, jobView(r, now)) : err(404, "NOT_FOUND", `export ${params[0]}`);
    }
    case "exportList": {
      const q = new URL(req.url).searchParams;
      const pid = q.get("project_id");
      if (pid !== null && !UUID_RE.test(pid)) return err(422, "INVALID_PAYLOAD", "query.project_id: Input should be a valid UUID");
      let limit = 20;
      const lr = q.get("limit");
      if (lr !== null) {
        if (!/^\d+$/.test(lr) || +lr < 1 || +lr > 50) return err(422, "INVALID_PAYLOAD", "query.limit: Input should be between 1 and 50");
        limit = +lr;
      }
      const jobs = [...s.jobs.values()].filter((r) => !pid || r.project_id === pid.toLowerCase())
        .sort((a, b) => b.createdMs - a.createdMs || (a.job_id < b.job_id ? 1 : -1)).slice(0, limit).map((r) => jobView(r, now));
      return json(200, { jobs });
    }
  }
  return json(404, { detail: "Not Found" });
}
