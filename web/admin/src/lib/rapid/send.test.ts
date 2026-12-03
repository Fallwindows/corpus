import { describe, expect, it } from "vitest";
import { ApiError } from "../api";
import { sendWithRetry } from "./send";

const sleep = async () => {};

describe("sending a decision", () => {
  it("retries 503 and network errors with the same call, then succeeds", async () => {
    let n = 0;
    const out = await sendWithRetry(async () => {
      n++;
      if (n === 1) throw new ApiError(503, "UNAVAILABLE", "down", 1000);
      if (n === 2) throw new ApiError(0, "NETWORK", "network");
      return "done";
    }, sleep);
    expect(out).toEqual({ kind: "ok", result: "done", replayed: true });
    expect(n).toBe(3);
  });
  it("409 INVALID_STATE is 'already resolved', not an error", async () => {
    const out = await sendWithRetry(async () => { throw new ApiError(409, "INVALID_STATE", "already"); }, sleep);
    expect(out.kind).toBe("already_resolved");
  });
  it("409 IDEMPOTENCY_CONFLICT is its own outcome", async () => {
    const out = await sendWithRetry(async () => { throw new ApiError(409, "IDEMPOTENCY_CONFLICT", "reused"); }, sleep);
    expect(out.kind).toBe("conflict");
  });
  it("403 means own work", async () => {
    const out = await sendWithRetry(async () => { throw new ApiError(403, "WORKER_NOT_ALLOWED", "own"); }, sleep);
    expect(out.kind).toBe("forbidden");
  });
  it("422 is a real error, not retried", async () => {
    let n = 0;
    const out = await sendWithRetry(async () => { n++; throw new ApiError(422, "INVALID_PAYLOAD", "bad"); }, sleep);
    expect(out).toMatchObject({ kind: "error", status: 422 });
    expect(n).toBe(1);
  });
  it("gives up as 'unavailable' after the attempts, so the caller can retry with the same key", async () => {
    let n = 0;
    const out = await sendWithRetry(async () => { n++; throw new ApiError(503, "UNAVAILABLE", "down"); }, sleep);
    expect(out.kind).toBe("unavailable");
    expect(n).toBe(4);
  });
});
