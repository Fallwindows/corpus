/** Typed client for the Corpus API (docs/contracts/openapi.yaml), via the Next.js /api proxy. */
import { isRetryableStatus, parseRetryAfter, type OutboxEntry, type TransportResult } from "./outbox";

export const API_BASE = "/api";

export type TaskKind = "label" | "double_label" | "gold" | "review" | "recheck";
export type WorkerStatus = "trial" | "trial_failed" | "standard" | "probation" | "flagged" | "reviewer" | "cut_off";
export type Role = "labeler" | "reviewer";

export interface AssetView {
  asset_id: string;
  media_type: string;
  thumb_url: string | null;
  media_url: string | null;
  width: number | null;
  height: number | null;
  duration_ms: number | null;
}

export interface Lease {
  task_ref: string;
  kind: TaskKind;
  project_id: string;
  lease_token: number;
  expires_at: string;
  asset: AssetView;
  schema_id: string;
  schema_version: number;
  label_under_review: Record<string, unknown> | null;
}

/** A lease plus the client-side clock offset derived from the response's Date header. */
export interface HeldLease extends Lease {
  /** server_now - client_now at claim time (ms); used for a skew-proof countdown */
  clock_offset_ms: number;
  role: Role;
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

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string, public retryAfterMs?: number) {
    super(message);
  }
  get retryable() { return this.status === 0 || isRetryableStatus(this.status); }
}

async function errorFrom(r: Response): Promise<ApiError> {
  let code = `HTTP_${r.status}`;
  let message = r.statusText || "request failed";
  try {
    const j = await r.json();
    if (j?.error?.code) { code = j.error.code; message = j.error.message ?? message; }
  } catch { /* non-JSON (proxy error page) */ }
  return new ApiError(r.status, code, message, parseRetryAfter(r.headers.get("retry-after")));
}

function headers(workerId: string, extra: Record<string, string> = {}): HeadersInit {
  return { "X-Worker-Id": workerId, "Content-Type": "application/json", ...extra };
}

async function call(path: string, init: RequestInit): Promise<Response> {
  try {
    return await fetch(`${API_BASE}${path}`, { cache: "no-store", ...init });
  } catch (e) {
    throw new ApiError(0, "NETWORK", String(e));
  }
}

export async function getMe(workerId: string): Promise<WorkerStatusView> {
  const r = await call("/v1/workers/me", { headers: headers(workerId) });
  if (!r.ok) throw await errorFrom(r);
  return r.json();
}

/** POST /v1/tasks/claim. Returns null on 204 (no work). */
export async function claim(workerId: string, projectId: string, role: Role): Promise<HeldLease | null> {
  const r = await call("/v1/tasks/claim", {
    method: "POST", headers: headers(workerId), body: JSON.stringify({ project_id: projectId, role }),
  });
  if (r.status === 204) return null;
  if (!r.ok) throw await errorFrom(r);
  const lease = (await r.json()) as Lease;
  const serverDate = Date.parse(r.headers.get("date") ?? "");
  const offset = Number.isNaN(serverDate) ? 0 : serverDate - Date.now();
  // The Date header has 1 s resolution; ignore offsets smaller than that.
  return { ...lease, clock_offset_ms: Math.abs(offset) < 1500 ? 0 : offset, role };
}

/** Outbox transport: POST entry.body with the entry's Idempotency-Key (same key on every retry). */
export async function sendEntry(e: OutboxEntry): Promise<TransportResult> {
  let r: Response;
  try {
    r = await fetch(`${API_BASE}${e.path}`, {
      method: "POST",
      cache: "no-store",
      headers: headers(e.workerId, { "Idempotency-Key": e.key }),
      body: e.body,
    });
  } catch (err) {
    return { type: "retry", error: `network: ${String(err)}` };
  }
  if (r.ok) {
    let body: unknown = null;
    try { body = await r.json(); } catch { /* empty */ }
    return { type: "ok", status: r.status, body, replayed: r.headers.get("idempotent-replay") === "true" };
  }
  const err = await errorFrom(r);
  if (isRetryableStatus(r.status)) {
    return { type: "retry", status: r.status, retryAfterMs: err.retryAfterMs, error: `${err.code}: ${err.message}` };
  }
  return { type: "fail", status: r.status, code: err.code, message: err.message };
}

export const paths = {
  submit: (ref: string) => `/v1/tasks/${ref}/submit`,
  decide: (ref: string) => `/v1/reviews/${ref}/decide`,
  release: (ref: string) => `/v1/tasks/${ref}/release`,
};

/** Codes that mean "this lease is gone": show a message and move on to the next task. */
export const LEASE_LOST_CODES = new Set(["LEASE_EXPIRED", "LEASE_MISMATCH", "INVALID_STATE", "NOT_FOUND"]);
