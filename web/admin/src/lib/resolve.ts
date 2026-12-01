// Resolve-dispute logic: one Idempotency-Key per *user action*, reused on every retry.
// Kept free of React so it can be unit-tested.
import { ApiError, type Resolution, type ResolveResult } from "./api";

export interface ResolveAction {
  ref: string;
  resolution: Resolution;
  note: string | null;
  /** generated once when the admin clicks; never regenerated for retries of the same click */
  key: string;
}

export function newKey(): string {
  return globalThis.crypto.randomUUID();
}

export function createResolveAction(ref: string, resolution: Resolution, note: string): ResolveAction {
  const trimmed = note.trim();
  return { ref, resolution, note: trimmed === "" ? null : trimmed, key: newKey() };
}

export type ResolveOutcome =
  | { kind: "ok"; result: ResolveResult; replayed: boolean }
  /** 409 INVALID_STATE: someone else resolved it first (or our earlier attempt landed unseen) */
  | { kind: "already_resolved"; message: string }
  /** 409 IDEMPOTENCY_CONFLICT: the key was already used with a different request body */
  | { kind: "conflict"; message: string }
  /** retries exhausted on 503 / network error; the SAME action (same key) can be retried by the user */
  | { kind: "unavailable"; message: string; retryAfterMs?: number }
  | { kind: "error"; status: number; code: string; message: string };

export interface ResolveDeps {
  send: (a: ResolveAction) => Promise<ResolveResult>;
  sleep: (ms: number) => Promise<void>;
  onRetry?: (attempt: number, waitMs: number) => void;
}

export const MAX_ATTEMPTS = 4;
const MIN_WAIT_MS = 500;
const MAX_WAIT_MS = 10_000;

/** Wait before retry n (1-based): honour Retry-After if present, else exponential backoff; clamped. */
export function backoffMs(attempt: number, retryAfterMs?: number): number {
  const base = retryAfterMs ?? MIN_WAIT_MS * 2 ** (attempt - 1);
  return Math.min(MAX_WAIT_MS, Math.max(retryAfterMs !== undefined ? 0 : MIN_WAIT_MS, base));
}

export async function runResolve(action: ResolveAction, deps: ResolveDeps): Promise<ResolveOutcome> {
  let last: ApiError | undefined;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    try {
      const result = await deps.send(action);
      return { kind: "ok", result, replayed: attempt > 1 };
    } catch (e) {
      if (!(e instanceof ApiError)) throw e;
      last = e;
      if (e.status === 409) {
        return e.code === "IDEMPOTENCY_CONFLICT"
          ? { kind: "conflict", message: e.message }
          : { kind: "already_resolved", message: e.message };
      }
      const retryable = e.status === 503 || e.status === 0;
      if (!retryable) return { kind: "error", status: e.status, code: e.code, message: e.message };
      if (attempt === MAX_ATTEMPTS) break;
      const wait = backoffMs(attempt, e.retryAfterMs);
      deps.onRetry?.(attempt, wait);
      await deps.sleep(wait); // same action.key on the next loop turn
    }
  }
  return { kind: "unavailable", message: last?.message ?? "unavailable", retryAfterMs: last?.retryAfterMs };
}
