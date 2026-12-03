// Worker administration: types (corpus/contracts/interfaces.py, docs/contracts/workers-feedback-examples.json),
// which actions a status allows, and error mapping. Pure; unit-tested in workers.test.ts.
import { ApiError, type WorkerStatus } from "./api";

export type WorkerAction = "probation" | "cut_off" | "reinstate" | "promote" | "demote";
export const WORKER_ACTIONS: WorkerAction[] = ["probation", "cut_off", "reinstate", "promote", "demote"];
export const COUNTRIES = ["US", "MX", "CO", "OTHER"] as const;
export type Country = (typeof COUNTRIES)[number];

export interface ReviewerSummary {
  calls: number; upheld: number; overturned: number; upheld_rate: number | null;
  last100_calls: number; last100_upheld_rate: number | null; below_threshold: boolean;
}
export interface SagaSummary {
  saga_id: string; kind: "probation_recheck" | "cutoff_recheck"; state: "running" | "waiting_results" | "done" | "failed";
  queued: number; passed: number; failed: number; created_at: string; updated_at: string;
}
export interface WorkerListItem {
  worker_id: string; display_name: string; country: Country; status: WorkerStatus; status_version: number; flagged: boolean;
  trial_passes: number; checks_passed: number; checks_failed: number; fail_rate: number | null; created_at: string;
  reviewer: ReviewerSummary | null; saga: SagaSummary | null;
}
export interface RecentLabel { task_ref: string; label_id: string; created_at: string; outcome: "submitted" | "approved" | "corrected" | "rejected" }
export interface HistoryEntry {
  entry_id: string; at: string; kind: string; task_ref?: string | null; from_status?: WorkerStatus | null; to_status?: WorkerStatus | null;
  reason?: string | null; action?: WorkerAction | null; admin_id?: string | null; note?: string | null;
  saga_id?: string | null; saga_kind?: string | null; saga_state?: string | null; detail: Record<string, unknown>;
}
export interface WorkerDetail extends WorkerListItem {
  timezone: string | null; updated_at: string; trial_size: number | null; gold_project_id: string | null;
  checks_total: number; labels_total: number; labels_7d: number; open_disputes: number;
  sagas: SagaSummary[]; recent_labels: RecentLabel[]; recent_facts: HistoryEntry[]; allowed_actions: WorkerAction[];
}
export interface WorkerPage { items: WorkerListItem[]; next_cursor: string | null }
export interface HistoryPage { items: HistoryEntry[]; next_cursor: string | null }
export interface WorkerActionBody { action: WorkerAction; expected_status_version: number; note: string; clear_flag?: boolean }
export interface WorkerActionResult {
  action: WorkerAction; from_status: WorkerStatus; to_status: WorkerStatus; saga: SagaSummary | null; message: string; worker: WorkerListItem;
}

/** Reviewers below 85 % upheld over their last 100 calls (at least 20) are flagged (decisions.md #63). */
export const UPHELD_THRESHOLD = 0.85;
export function reviewerFlagged(r: ReviewerSummary | null | undefined): boolean {
  if (!r) return false;
  return r.below_threshold || (r.last100_upheld_rate != null && r.last100_calls >= 20 && r.last100_upheld_rate < UPHELD_THRESHOLD);
}

export const pctText = (r: number | null | undefined, digits = 0) => (r == null ? "—" : `${(r * 100).toFixed(digits)}%`);

/** Which i18n key spells out what an action does to a worker in this status. */
export function consequenceKey(action: WorkerAction, status: WorkerStatus): string {
  if (action === "reinstate") return status === "trial_failed" ? "wa.c.reinstateTrialFailed" : status === "flagged" ? "wa.c.reinstateFlagged" : "wa.c.reinstateCutOff";
  return `wa.c.${action}`;
}

/** The buttons to show: always in the same order, only what the server allows (`allowed_actions`). */
export function visibleActions(allowed: WorkerAction[] | undefined): WorkerAction[] {
  return WORKER_ACTIONS.filter((a) => allowed?.includes(a));
}

export interface MappedWorkerError { key: string; kind: "conflict" | "notEnoughGold" | "sagaActive" | "own" | "idem" | "unavailable" | "other"; vars?: Record<string, string | number> }

/** Server refusal -> what to tell the admin. A 409 on the version means someone else changed the worker: offer a refresh. */
export function mapWorkerError(e: ApiError): MappedWorkerError {
  if (e.code === "NOT_ENOUGH_GOLD") return { key: "wa.err.notEnoughGold", kind: "notEnoughGold", vars: { msg: e.message } };
  if (e.status === 409 && e.code === "INVALID_STATE") {
    if (/saga/i.test(e.message)) return { key: "wa.err.sagaActive", kind: "sagaActive", vars: { msg: e.message } };
    return { key: "wa.err.conflict", kind: "conflict" };
  }
  if (e.status === 409 && e.code === "IDEMPOTENCY_CONFLICT") return { key: "wa.err.idem", kind: "idem" };
  if (e.status === 403) return { key: "wa.err.own", kind: "own" };
  if (e.status === 503 || e.status === 0) return { key: "wa.err.unavailable", kind: "unavailable" };
  return { key: "wa.err.other", kind: "other", vars: { msg: e.message } };
}

/** One Idempotency-Key per (worker, action, version, note): a retry of the same request reuses it, a changed one gets a new key. */
export function makeKeyHolder(make: () => string = () => globalThis.crypto.randomUUID()) {
  let last: { sig: string; key: string } | null = null;
  return (sig: string) => {
    if (!last || last.sig !== sig) last = { sig, key: make() };
    return last.key;
  };
}

export const timelineKind = (e: HistoryEntry): "status" | "admin" | "check" | "saga" | "reviewer" | "gold" => {
  if (e.kind === "admin_override") return "admin";
  if (e.kind === "status_change") return "status";
  if (e.kind.startsWith("saga_")) return "saga";
  if (e.kind.startsWith("reviewer_")) return "reviewer";
  if (e.kind.startsWith("gold_")) return "gold";
  return "check";
};

export function sagaProgress(s: SagaSummary): { done: number; total: number; pct: number } {
  const done = s.passed + s.failed;
  const total = Math.max(s.queued, done);
  return { done, total, pct: total === 0 ? (s.state === "done" ? 100 : 0) : Math.round((100 * done) / total) };
}
