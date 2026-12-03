// Sending one resolve call with the retry rules of the old detail page: one Idempotency-Key per decision,
// reused on every retry; 503 / network errors back off and retry; 409, 403 and 422 are answers, not failures.
import { ApiError } from "../api";
import { MAX_ATTEMPTS, backoffMs } from "../resolve";

export type SendOutcome<T> =
  | { kind: "ok"; result: T; replayed: boolean }
  /** 409 INVALID_STATE: another admin resolved it first. Not an error: say so and move on. */
  | { kind: "already_resolved" }
  /** 409 IDEMPOTENCY_CONFLICT: the key was used with a different body (should never happen) */
  | { kind: "conflict"; message: string }
  /** 403 WORKER_NOT_ALLOWED: this is the admin's own work */
  | { kind: "forbidden" }
  | { kind: "unavailable"; message: string }
  | { kind: "error"; status: number; code: string; message: string };

export async function sendWithRetry<T>(
  send: () => Promise<T>,
  sleep: (ms: number) => Promise<void>,
  onRetry?: (attempt: number, waitMs: number) => void,
): Promise<SendOutcome<T>> {
  let last: ApiError | undefined;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    try {
      return { kind: "ok", result: await send(), replayed: attempt > 1 };
    } catch (e) {
      if (!(e instanceof ApiError)) throw e;
      last = e;
      if (e.status === 409) return e.code === "IDEMPOTENCY_CONFLICT" ? { kind: "conflict", message: e.message } : { kind: "already_resolved" };
      if (e.status === 403) return { kind: "forbidden" };
      const retryable = e.status === 503 || e.status === 0;
      if (!retryable) return { kind: "error", status: e.status, code: e.code, message: e.message };
      if (attempt === MAX_ATTEMPTS) break;
      const wait = backoffMs(attempt, e.retryAfterMs);
      onRetry?.(attempt, wait);
      await sleep(wait);
    }
  }
  return { kind: "unavailable", message: last?.message ?? "unavailable" };
}
