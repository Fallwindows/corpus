import { describe, expect, it, vi } from "vitest";
import { ApiError, parseRetryAfter } from "./api";
import { MAX_ATTEMPTS, backoffMs, createResolveAction, runResolve, type ResolveAction } from "./resolve";

const OK = { dispute_ref: "d1", task_ref: "t1", task_state: "approved" };
const sleep = () => Promise.resolve();

describe("createResolveAction", () => {
  it("generates a distinct key per action and trims the note", () => {
    const a = createResolveAction("d1", "approve", "  fine  ");
    const b = createResolveAction("d1", "approve", "  fine  ");
    expect(a.key).not.toBe(b.key);
    expect(a.key.length).toBeGreaterThanOrEqual(1);
    expect(a.key.length).toBeLessThanOrEqual(128);
    expect(a.note).toBe("fine");
    expect(createResolveAction("d1", "reject", "   ").note).toBeNull();
  });
});

describe("runResolve", () => {
  it("reuses the SAME key and body across 503 retries", async () => {
    const seen: ResolveAction[] = [];
    const send = vi
      .fn()
      .mockImplementationOnce(async (a: ResolveAction) => {
        seen.push(a);
        throw new ApiError(503, "UNAVAILABLE", "down", 1000);
      })
      .mockImplementationOnce(async (a: ResolveAction) => {
        seen.push(a);
        throw new ApiError(0, "NETWORK", "net");
      })
      .mockImplementationOnce(async (a: ResolveAction) => {
        seen.push(a);
        return OK;
      });
    const waits: number[] = [];
    const action = createResolveAction("d1", "approve", "ok");
    const out = await runResolve(action, { send, sleep, onRetry: (_, w) => waits.push(w) });
    expect(out).toEqual({ kind: "ok", result: OK, replayed: true });
    expect(send).toHaveBeenCalledTimes(3);
    expect(new Set(seen.map((s) => s.key)).size).toBe(1);
    expect(seen[0].key).toBe(action.key);
    expect(waits[0]).toBe(1000); // Retry-After honoured
  });

  it("first-try success is not flagged as replayed", async () => {
    const out = await runResolve(createResolveAction("d", "reject", ""), { send: async () => OK, sleep });
    expect(out).toMatchObject({ kind: "ok", replayed: false });
  });

  it("gives up after MAX_ATTEMPTS and reports unavailable (action stays retryable with same key)", async () => {
    const send = vi.fn().mockRejectedValue(new ApiError(503, "UNAVAILABLE", "shard down", 2000));
    const out = await runResolve(createResolveAction("d", "approve", ""), { send, sleep });
    expect(send).toHaveBeenCalledTimes(MAX_ATTEMPTS);
    expect(out).toEqual({ kind: "unavailable", message: "shard down", retryAfterMs: 2000 });
  });

  it("does not retry 409 INVALID_STATE", async () => {
    const send = vi.fn().mockRejectedValue(new ApiError(409, "INVALID_STATE", "already resolved"));
    const out = await runResolve(createResolveAction("d", "approve", ""), { send, sleep });
    expect(send).toHaveBeenCalledTimes(1);
    expect(out).toEqual({ kind: "already_resolved", message: "already resolved" });
  });

  it("does not retry 409 IDEMPOTENCY_CONFLICT", async () => {
    const send = vi.fn().mockRejectedValue(new ApiError(409, "IDEMPOTENCY_CONFLICT", "key reused"));
    const out = await runResolve(createResolveAction("d", "approve", ""), { send, sleep });
    expect(send).toHaveBeenCalledTimes(1);
    expect(out.kind).toBe("conflict");
  });

  it("does not retry 4xx other than 409", async () => {
    const send = vi.fn().mockRejectedValue(new ApiError(403, "WORKER_NOT_ALLOWED", "admin only"));
    const out = await runResolve(createResolveAction("d", "approve", ""), { send, sleep });
    expect(send).toHaveBeenCalledTimes(1);
    expect(out).toMatchObject({ kind: "error", status: 403, code: "WORKER_NOT_ALLOWED" });
  });
});

describe("backoff / Retry-After", () => {
  it("falls back to exponential backoff and clamps", () => {
    expect(backoffMs(1)).toBe(500);
    expect(backoffMs(2)).toBe(1000);
    expect(backoffMs(3)).toBe(2000);
    expect(backoffMs(9)).toBe(10_000);
    expect(backoffMs(1, 120_000)).toBe(10_000);
    expect(backoffMs(1, 1000)).toBe(1000);
  });
  it("parses Retry-After seconds and dates", () => {
    expect(parseRetryAfter("1")).toBe(1000);
    expect(parseRetryAfter(null)).toBeUndefined();
    expect(parseRetryAfter("nonsense")).toBeUndefined();
    const now = Date.parse("2026-01-01T00:00:00Z");
    expect(parseRetryAfter("Thu, 01 Jan 2026 00:00:05 GMT", now)).toBe(5000);
  });
});
