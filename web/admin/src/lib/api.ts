// Thin client over the Corpus API v0 (docs/contracts/openapi.yaml). Calls go to /api/*, which
// next.config.mjs rewrites to CORPUS_API_URL. Only endpoints that exist in openapi.yaml are used.

import type { HistoryPage, WorkerActionBody, WorkerActionResult, WorkerDetail, WorkerPage } from "./workers";
import type { ExportJob, ExportList } from "./exports";
import type { ProgressReport } from "./progress";
import type { ClassExampleTicket, ProjectConfig, ProjectStatus, UploadTicket } from "./projects";
import type {
  BulkBody, BulkResult, DecisionHoldResult, DecisionList, DecisionResolveBody, DecisionResolveResult,
  DisputeDetail, DisputePage, QueueFilter, ResolveStats,
} from "./rapid/types";

export const DISPUTE_KINDS = [
  "consensus_disagreement",
  "review_rejected",
  "recheck_failed",
  "gold_failed",
] as const;
export type DisputeKind = (typeof DISPUTE_KINDS)[number];

export const WORKER_STATUSES = [
  "trial",
  "trial_failed",
  "standard",
  "probation",
  "flagged",
  "reviewer",
  "cut_off",
] as const;
export type WorkerStatus = (typeof WORKER_STATUSES)[number];

export interface DisputeView {
  dispute_ref: string;
  task_ref: string;
  kind: DisputeKind;
  asset_id: string;
  labeler_id: string | null;
  created_at: string;
  state: "open" | "resolved";
  /** the open list carries these so a row can link to Rapid Resolve */
  project_id?: string | null;
  card_ref?: string | null;
}

export interface WorkerStatusView {
  worker_id: string;
  status: WorkerStatus;
  status_version: number;
  flagged: boolean;
  trial_passes: number;
  checks_passed: number;
  checks_failed: number;
}

export interface RoutingInfo {
  routing_version: number;
  shards: { shard_id: string; state: string; buckets: number }[];
  migrations_in_flight: {
    migration_id: string;
    bucket: number;
    source_shard: string;
    target_shard: string;
    phase: string;
  }[];
}

/** accept_correction: only on a dispute carrying a reviewer's correction (decisions.md #53). */
export type Resolution = "approve" | "reject" | "accept_correction";

export interface ResolveResult {
  dispute_ref: string;
  task_ref: string;
  task_state: string;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
    public retryAfterMs?: number,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export const DEFAULT_ADMIN_ID = "00000000-0000-4000-8000-0000000000ad";

// The signed-in admin's worker id comes from the session (GET /api/demo/me, read once by the Shell).
// In local mode the /api proxy overrides X-Worker-Id from the signed cookie anyway.
let adminId = DEFAULT_ADMIN_ID;
export function getAdminId(): string {
  return adminId;
}
export function setAdminId(id: string): void {
  adminId = id;
}

/** Parses `Retry-After` (delta-seconds or HTTP date) into ms; undefined if absent/garbled. */
export function parseRetryAfter(v: string | null, now = Date.now()): number | undefined {
  if (!v) return undefined;
  const n = Number(v);
  if (Number.isFinite(n) && n >= 0) return Math.round(n * 1000);
  const t = Date.parse(v);
  return Number.isNaN(t) ? undefined : Math.max(0, t - now);
}

export interface RequestOpts {
  method?: "GET" | "POST" | "PATCH";
  body?: unknown;
  idempotencyKey?: string;
  /** act as this worker (X-Worker-Id); defaults to the admin id */
  workerId?: string;
  admin?: boolean;
  signal?: AbortSignal;
  /** let the request outlive the page (pending decisions sent while the admin leaves) */
  keepalive?: boolean;
}

export async function request<T>(path: string, opts: RequestOpts = {}): Promise<T> {
  const headers: Record<string, string> = {
    "X-Worker-Id": opts.workerId ?? getAdminId(),
    Accept: "application/json",
  };
  if (opts.admin !== false) headers["X-Admin"] = "1";
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  if (opts.idempotencyKey) headers["Idempotency-Key"] = opts.idempotencyKey;

  let res: Response;
  try {
    res = await fetch(`/api${path}`, {
      method: opts.method ?? "GET",
      headers,
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      cache: "no-store",
      signal: opts.signal,
      keepalive: opts.keepalive,
    });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "NETWORK", "network error");
  }
  if (!res.ok) {
    let code = `HTTP_${res.status}`;
    let message = res.statusText;
    try {
      const j = await res.json();
      code = j?.error?.code ?? code;
      message = j?.error?.message ?? message;
    } catch {
      /* non-JSON error body (e.g. proxy 502) */
    }
    throw new ApiError(res.status, code, message, parseRetryAfter(res.headers.get("Retry-After")));
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export const api = {
  /** Rapid Resolve (decisions.md #57-#66). The server skips cards held by another admin and the caller's own work. */
  decisions: (f: QueueFilter, limit = 20, exclude: string[] = [], signal?: AbortSignal) => {
    const q = new URLSearchParams({ order: f.order, limit: String(limit) });
    if (f.project_id) q.set("project_id", f.project_id);
    if (f.labeler_id) q.set("labeler_id", f.labeler_id);
    if (f.kind) q.set("kind", f.kind);
    if (f.class_pair) q.set("class_pair", f.class_pair);
    if (exclude.length) q.set("exclude", exclude.join(","));
    return request<DecisionList>(`/v1/admin/decisions?${q}`, { signal });
  },
  hold: (cardRef: string) =>
    request<DecisionHoldResult>(`/v1/admin/decisions/${encodeURIComponent(cardRef)}/hold`, { method: "POST" }),
  resolveCard: (cardRef: string, body: DecisionResolveBody, idempotencyKey: string, keepalive = false) =>
    request<DecisionResolveResult>(`/v1/admin/decisions/${encodeURIComponent(cardRef)}/resolve`, {
      method: "POST", body, idempotencyKey, keepalive,
    }),
  bulk: (body: BulkBody, idempotencyKey: string) =>
    request<BulkResult>("/v1/admin/decisions/bulk", { method: "POST", body, idempotencyKey }),
  /** Count and preview only; writes nothing and needs no Idempotency-Key. */
  bulkDryRun: (body: BulkBody, signal?: AbortSignal) =>
    request<BulkResult>("/v1/admin/decisions/bulk", { method: "POST", body: { ...body, dry_run: true }, signal }),
  /** Progress by vendor then project (docs/contracts/export.md; decisions.md #81, #82). */
  progress: (days: number, projectId?: string, signal?: AbortSignal) => {
    const q = new URLSearchParams({ days: String(days) });
    if (projectId) q.set("project_id", projectId);
    return request<ProgressReport>(`/v1/admin/progress?${q}`, { signal });
  },
  exportStart: (projectId: string, idempotencyKey: string) =>
    request<ExportJob>("/v1/admin/exports", { method: "POST", body: { project_id: projectId }, idempotencyKey }),
  exportJob: (jobId: string, signal?: AbortSignal) => request<ExportJob>(`/v1/admin/exports/${encodeURIComponent(jobId)}`, { signal }),
  exportList: (projectId: string, limit = 5, signal?: AbortSignal) =>
    request<ExportList>(`/v1/admin/exports?${new URLSearchParams({ project_id: projectId, limit: String(limit) })}`, { signal }),
  statsResolve: (signal?: AbortSignal) => request<ResolveStats>("/v1/admin/stats/resolve", { signal }),
  disputeDetail: (ref: string, signal?: AbortSignal) =>
    request<DisputeDetail>(`/v1/admin/disputes/${encodeURIComponent(ref)}`, { signal }),
  disputesResolved: (limit: number, cursor: string | null, kind: DisputeKind | null, signal?: AbortSignal) => {
    const q = new URLSearchParams({ state: "resolved", limit: String(limit) });
    if (cursor) q.set("cursor", cursor);
    if (kind) q.set("kind", kind);
    return request<DisputePage>(`/v1/admin/disputes?${q}`, { signal });
  },
  disputes: (limit = 1000, signal?: AbortSignal) =>
    request<DisputeView[]>(`/v1/admin/disputes?limit=${limit}`, { signal }),
  /** Project setup (decisions.md #51). PATCH needs no Idempotency-Key: a no-op patch is harmless to retry. */
  projects: (status?: ProjectStatus, signal?: AbortSignal) =>
    request<ProjectConfig[]>(`/v1/admin/projects${status ? `?status=${status}` : ""}`, { signal }),
  project: (id: string, signal?: AbortSignal) => request<ProjectConfig>(`/v1/admin/projects/${encodeURIComponent(id)}`, { signal }),
  createProject: (body: Record<string, unknown>, idempotencyKey: string) =>
    request<ProjectConfig>("/v1/admin/projects", { method: "POST", body, idempotencyKey }),
  patchProject: (id: string, body: Record<string, unknown>) =>
    request<ProjectConfig>(`/v1/admin/projects/${encodeURIComponent(id)}`, { method: "PATCH", body }),
  goldUpload: (id: string, body: Record<string, unknown>, idempotencyKey: string) =>
    request<UploadTicket>(`/v1/admin/projects/${encodeURIComponent(id)}/gold-uploads`, { method: "POST", body, idempotencyKey }),
  classExample: (id: string, body: Record<string, unknown>, idempotencyKey: string) =>
    request<ClassExampleTicket>(`/v1/admin/projects/${encodeURIComponent(id)}/class-examples`, { method: "POST", body, idempotencyKey }),
  routing: (signal?: AbortSignal) => request<RoutingInfo>("/v1/admin/routing", { signal }),
  /** Worker administration (docs/contracts/openapi.yaml, decisions.md #68-#71). */
  workers: (q: Record<string, string | number | boolean | undefined>, signal?: AbortSignal) => {
    const p = new URLSearchParams();
    for (const [k, v] of Object.entries(q)) if (v !== undefined && v !== "") p.set(k, String(v));
    return request<WorkerPage>(`/v1/admin/workers?${p}`, { signal });
  },
  workerDetail: (id: string, signal?: AbortSignal) => request<WorkerDetail>(`/v1/admin/workers/${encodeURIComponent(id)}`, { signal }),
  workerHistory: (id: string, cursor: string | null, signal?: AbortSignal) =>
    request<HistoryPage>(`/v1/admin/workers/${encodeURIComponent(id)}/history?limit=50${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`, { signal }),
  workerAction: (id: string, body: WorkerActionBody, idempotencyKey: string) =>
    request<WorkerActionResult>(`/v1/admin/workers/${encodeURIComponent(id)}/status`, { method: "POST", body, idempotencyKey }),
  /** Admin acting as another worker: GET /v1/workers/me reads the *calling* worker's status. */
  worker: (id: string, signal?: AbortSignal) =>
    request<WorkerStatusView>("/v1/workers/me", { workerId: id, admin: false, signal }),
  resolve: (ref: string, resolution: Resolution, note: string | null, idempotencyKey: string) =>
    request<ResolveResult>(`/v1/admin/disputes/${encodeURIComponent(ref)}/resolve`, {
      method: "POST",
      body: { resolution, note },
      idempotencyKey,
    }),
};

export const DISPUTES_LIMIT = 1000;
