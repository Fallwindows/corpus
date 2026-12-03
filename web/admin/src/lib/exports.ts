// Export jobs (docs/contracts/export.md): types and the pure state machine behind the export panel.
// Polling every 2 s while a job is queued or running; one Idempotency-Key per click, kept for retries of that click.
import { ApiError } from "./api";

export type ExportStatus = "queued" | "running" | "done" | "failed";

export interface ExportJob {
  job_id: string;
  project_id: string;
  status: ExportStatus;
  export_version: number;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  // the contract example leaves these out of a queued job (all default to 0), so read them with `?? 0`
  buckets_total?: number;
  buckets_done?: number;
  rows?: number;
  bytes?: number;
  error?: string | null;
  file_name?: string | null;
  download_url?: string | null;
  download_expires_at?: string | null;
}
export interface ExportList { jobs: ExportJob[] }

export const POLL_MS = 2000;
export const LINK_MINUTES = 15;

export const isActive = (j: Pick<ExportJob, "status">) => j.status === "queued" || j.status === "running";

export function progressPct(j: Pick<ExportJob, "buckets_done" | "buckets_total" | "status">): number {
  if (j.status === "done") return 100;
  const total = j.buckets_total ?? 0;
  if (!(total > 0)) return 0;
  return Math.max(0, Math.min(100, Math.floor(((j.buckets_done ?? 0) / total) * 100)));
}

/** "168 KB", "1.2 MB": decimal units, one decimal above 10 KB. */
export function formatBytes(n: number): string {
  if (n < 1000) return `${n} B`;
  if (n < 1_000_000) return `${(n / 1000).toFixed(n < 10_000 ? 1 : 0)} KB`;
  if (n < 1_000_000_000) return `${(n / 1_000_000).toFixed(1)} MB`;
  return `${(n / 1_000_000_000).toFixed(1)} GB`;
}

export type ExportUi =
  | { phase: "idle"; key: null }
  | { phase: "starting"; key: string }
  | { phase: "start_failed"; key: string; error: StartError }
  | { phase: "active"; key: null; job: ExportJob; pollErrors: number }
  | { phase: "done"; key: null; job: ExportJob }
  | { phase: "failed"; key: null; job: ExportJob };

export type StartError = { kind: "unavailable" | "notFound" | "other"; message: string };

export type ExportEvent =
  | { type: "click"; newKey: string }
  | { type: "started"; job: ExportJob }
  | { type: "startFailed"; error: StartError }
  | { type: "job"; job: ExportJob }          // a poll or an attach (the newest job of the project)
  | { type: "pollFailed" }
  | { type: "reset" };

export const INITIAL: ExportUi = { phase: "idle", key: null };

/** The phase a job puts the panel in. */
export function phaseOf(job: ExportJob, pollErrors = 0): ExportUi {
  if (job.status === "done") return { phase: "done", key: null, job };
  if (job.status === "failed") return { phase: "failed", key: null, job };
  return { phase: "active", key: null, job, pollErrors };
}

export function reduce(s: ExportUi, e: ExportEvent): ExportUi {
  switch (e.type) {
    case "click":
      // a retry after a failed start keeps the key made by the first click; anything else makes a new one
      return s.phase === "start_failed" ? { phase: "starting", key: s.key } : { phase: "starting", key: e.newKey };
    case "started": return phaseOf(e.job);
    case "startFailed": return s.phase === "starting" ? { phase: "start_failed", key: s.key, error: e.error } : s;
    case "job": return s.phase === "starting" ? s : phaseOf(e.job); // a late poll never overrides a click in flight
    case "pollFailed": return s.phase === "active" ? { ...s, pollErrors: s.pollErrors + 1 } : s;
    case "reset": return INITIAL;
  }
}

export const shouldPoll = (s: ExportUi): s is Extract<ExportUi, { phase: "active" }> => s.phase === "active";

/** What a failed POST /exports means for the panel. 409 INVALID_STATE (another export is active) is handled by the caller (attach). */
export function startError(e: unknown): StartError & { active: boolean } {
  if (e instanceof ApiError) {
    if (e.status === 409 && e.code === "INVALID_STATE") return { kind: "other", message: e.message, active: true };
    if (e.status === 404) return { kind: "notFound", message: e.message, active: false };
    if (e.status === 0 || e.status === 503) return { kind: "unavailable", message: e.message, active: false };
    return { kind: "other", message: `${e.status} ${e.code}: ${e.message}`, active: false };
  }
  return { kind: "other", message: String(e), active: false };
}

/** The newest queued or running job in a list (newest first), or undefined. */
export function activeJob(jobs: ExportJob[]): ExportJob | undefined {
  return jobs.find(isActive);
}
