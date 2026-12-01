// Thin client over the Corpus API v0 (docs/contracts/openapi.yaml). Calls go to /api/*, which
// next.config.mjs rewrites to CORPUS_API_URL. Only endpoints that exist in openapi.yaml are used.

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

export type Resolution = "approve" | "reject";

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
const ADMIN_KEY = "corpus.admin.workerId";

export function getAdminId(): string {
  try {
    return window.localStorage.getItem(ADMIN_KEY) || DEFAULT_ADMIN_ID;
  } catch {
    return DEFAULT_ADMIN_ID;
  }
}

export function setAdminId(id: string): void {
  try {
    window.localStorage.setItem(ADMIN_KEY, id);
  } catch {
    /* storage unavailable: header falls back to the default */
  }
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
  method?: "GET" | "POST";
  body?: unknown;
  idempotencyKey?: string;
  /** act as this worker (X-Worker-Id); defaults to the admin id */
  workerId?: string;
  admin?: boolean;
  signal?: AbortSignal;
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
  disputes: (limit = 1000, signal?: AbortSignal) =>
    request<DisputeView[]>(`/v1/admin/disputes?limit=${limit}`, { signal }),
  routing: (signal?: AbortSignal) => request<RoutingInfo>("/v1/admin/routing", { signal }),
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
