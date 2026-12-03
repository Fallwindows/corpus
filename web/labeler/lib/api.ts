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
  /** 1280 px WebP work image (the original for older assets). Boxes stay in original pixels
   *  (width/height below), so scale by width / naturalWidth when drawing on it (decisions.md #55). */
  work_url: string | null;
  width: number | null;
  height: number | null;
  duration_ms: number | null;
}

/** One project class (decisions.md #42): `id` is what payloads carry. */
export interface ProjectClass {
  id: string;
  label_en: string;
  label_es: string;
  color: string;
}

export interface ClassExamples {
  positive: string[];
  negative: string[];
}

/** The project part of every lease (decisions.md #46). class_examples hold presigned URLs. */
export interface ProjectBrief {
  name: string;
  classes: ProjectClass[];
  instructions_md: string;
  multi_label: boolean;
  config_version: number;
  class_examples: Record<string, ClassExamples>;
  /** false for single-choice classification (classify@1): reviewers approve or reject only. */
  fix_allowed: boolean;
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
  project: ProjectBrief;
}

/** A lease plus the client-side clock offset derived from the response's Date header. */
export interface HeldLease extends Lease {
  /** server_now - client_now at claim time (ms); used for a skew-proof countdown */
  clock_offset_ms: number;
  role: Role;
}

/** Reviewer call (decisions.md #52). `fix` carries `corrected_payload`. */
export type ReviewDecision = "approve" | "reject" | "fix";

export interface ReviewRequest {
  lease_token: number;
  decision: ReviewDecision;
  reason?: string | null;
  /** Required for `fix`; on a fix_allowed=false project a `reject` names the correct class here. */
  corrected_payload?: Record<string, unknown> | null;
}

export interface ReviewResult {
  review_id: string;
  task_ref: string;
  reviewed_task_ref: string;
  reviewed_task_state: string;
  dispute_ref: string | null;
  correction_id: string | null;
  severity: "minor" | "major" | null;
  score: number | null;
}

/** POST /v1/reviews/{ref}/preview-fix: what decide(fix) would do with this correction. */
export interface PreviewFixResult {
  severity: "minor" | "major";
  score: number;
}

/**
 * Labeler feedback, My work, reviewer calls, skip, late submit and the /me extras:
 * docs/contracts/openapi.yaml (decisions.md #72-#78) and workers-feedback-examples.json.
 */
export interface WorkerStatusView {
  worker_id: string;
  status: WorkerStatus;
  status_version: number;
  flagged: boolean;
  trial_passes: number;
  checks_passed: number;
  checks_failed: number;
  /** GET /v1/workers/me extras (all optional so an older server still renders) */
  timezone?: string | null;
  trial_size?: number | null;
  /** the worker's local date the three counters are for, YYYY-MM-DD */
  today?: string | null;
  labels_today?: number;
  approved_today?: number;
  corrected_today?: number;
  feedback_unseen?: number;
  /** of those, how many are corrections ("2 of your labels were corrected") */
  corrections_unseen?: number;
}

/** What happened to one of the worker's labels (the UI's words for FeedbackItem.outcome). */
export type WorkStatus = "approved" | "in_review" | "corrected" | "rejected" | "gold_pass" | "gold_fail";

export interface FeedbackItem {
  feedback_id: string;
  task_ref: string;
  created_at: string;
  updated_at: string;
  source: "review" | "correction" | "admin" | "gold";
  outcome: "approved" | "corrected" | "rejected" | "pending" | "passed" | "failed";
  severity: "minor" | "major" | null;
  is_recheck: boolean;
  seen: boolean;
  /** false for practice (gold) tasks: there is nothing to show but pass or fail */
  has_detail: boolean;
}

export interface FeedbackPage {
  items: FeedbackItem[];
  next_cursor: string | null;
  unseen: number;
  corrections_unseen: number;
}

export interface FeedbackLabel {
  payload: Record<string, unknown>;
  created_at: string;
  severity?: "minor" | "major" | null;
  score?: number | null;
}

/** GET /v1/workers/me/feedback/{task_ref}: before / after, the reviewer's reason (never who), an admin's note. */
export interface FeedbackDetail {
  feedback: FeedbackItem;
  asset: AssetView;
  project: ProjectBrief;
  schema_id: string;
  schema_version: number;
  original: FeedbackLabel;
  corrected: FeedbackLabel | null;
  reason: { chips: string[]; note: string | null } | null;
  admin_note: string | null;
}

const OUTCOME: Record<FeedbackItem["outcome"], WorkStatus> = {
  approved: "approved", pending: "in_review", corrected: "corrected", rejected: "rejected", passed: "gold_pass", failed: "gold_fail",
};
export const statusOf = (f: Pick<FeedbackItem, "outcome">): WorkStatus => OUTCOME[f.outcome] ?? "in_review";

export interface ReviewerSummary {
  calls: number;
  upheld: number;
  overturned: number;
  /** 0..1; null until the reviewer has a graded call */
  upheld_rate: number | null;
  last100_calls: number;
  last100_upheld_rate: number | null;
  below_threshold: boolean;
}

/** One reviewer call that an admin changed. Never the labeler. */
export interface ReviewerCallItem {
  task_ref: string;
  decided_at: string;
  call: "reject" | "fix";
  admin_choice: "overturn" | "keep_original" | "both_wrong" | null;
  admin_note: string | null;
}

export interface ReviewerCalls {
  summary: ReviewerSummary;
  items: ReviewerCallItem[];
  next_cursor: string | null;
}

export type SkipReason = "cant_see" | "not_sure" | "image_broken" | "other";
export const SKIP_REASONS: SkipReason[] = ["cant_see", "not_sure", "image_broken", "other"];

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

/** Plain GET helper for the read routes (no outbox: a failed read just shows "try again"). */
async function read<T>(path: string, workerId: string): Promise<T> {
  const r = await call(path, { headers: headers(workerId) });
  if (!r.ok) throw await errorFrom(r);
  return r.json();
}

export const getFeedback = (workerId: string, cursor?: string | null, limit = 30) =>
  read<FeedbackPage>(`/v1/workers/me/feedback?limit=${limit}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`, workerId);
export const getFeedbackDetail = (workerId: string, taskRef: string) =>
  read<FeedbackDetail>(`/v1/workers/me/feedback/${taskRef}`, workerId);
export const getReviewerCalls = (workerId: string) => read<ReviewerCalls>("/v1/workers/me/reviewer-calls?limit=50", workerId);

async function post(path: string, workerId: string, body: unknown): Promise<void> {
  const r = await call(path, { method: "POST", headers: headers(workerId), body: JSON.stringify(body) });
  if (!r.ok) throw await errorFrom(r);
}
/** Mark feedback up to `upTo` (an ISO time) as seen; the home card clears. */
export const markFeedbackSeen = (workerId: string, upTo?: string) =>
  post("/v1/workers/me/feedback/seen", workerId, upTo ? { up_to: upTo } : {});
/** Set once from the browser; the same value again is a no-op, a different one is 409. */
export const setTimezone = (workerId: string, tz: string) => post("/v1/workers/me/timezone", workerId, { tz });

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

/** POST /v1/reviews/{ref}/preview-fix (read-only, no Idempotency-Key): the live minor/major badge. */
export async function previewFix(workerId: string, ref: string, leaseToken: number,
                                  correctedPayload: Record<string, unknown>): Promise<PreviewFixResult> {
  const r = await call(paths.previewFix(ref), {
    method: "POST", headers: headers(workerId),
    body: JSON.stringify({ lease_token: leaseToken, corrected_payload: correctedPayload }),
  });
  if (!r.ok) throw await errorFrom(r);
  return r.json();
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
  previewFix: (ref: string) => `/v1/reviews/${ref}/preview-fix`,
  release: (ref: string) => `/v1/tasks/${ref}/release`,
};

/** Codes that mean "this lease is gone": show a message and move on to the next task. */
export const LEASE_LOST_CODES = new Set(["LEASE_EXPIRED", "LEASE_MISMATCH", "INVALID_STATE", "NOT_FOUND"]);
