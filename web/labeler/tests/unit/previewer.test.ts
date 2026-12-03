import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Previewer, type Badge } from "@/lib/previewer";

const MINOR = { severity: "minor" as const, score: 0.95 };
const MAJOR = { severity: "major" as const, score: 0.4 };

function setup(fetchPreview: (p: Record<string, unknown>) => Promise<typeof MINOR | typeof MAJOR>) {
  const seen: Badge[] = [];
  const pv = new Previewer(fetchPreview, (b) => seen.push(b), 350);
  return { pv, seen, last: () => seen[seen.length - 1] };
}

beforeEach(() => { vi.useFakeTimers(); });
afterEach(() => { vi.useRealTimers(); });

describe("live minor/major badge", () => {
  it("debounces: many edits, one call, with the last payload", async () => {
    const fetchPreview = vi.fn(async () => MINOR);
    const { pv, last } = setup(fetchPreview);
    pv.request({ n: 1 }); pv.request({ n: 2 }); pv.request({ n: 3 });
    expect(last()).toEqual({ state: "checking" });
    await vi.advanceTimersByTimeAsync(349);
    expect(fetchPreview).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(2);
    expect(fetchPreview).toHaveBeenCalledTimes(1);
    expect(fetchPreview).toHaveBeenCalledWith({ n: 3 });
    expect(last()).toEqual({ state: "ready", severity: "minor", score: 0.95 });
  });

  it("flips minor to major when the next edit is scored major", async () => {
    const { pv, last } = setup(async (p) => (p.big ? MAJOR : MINOR));
    pv.request({ big: false });
    await vi.advanceTimersByTimeAsync(400);
    expect(last()).toMatchObject({ state: "ready", severity: "minor" });
    pv.request({ big: true });
    await vi.advanceTimersByTimeAsync(400);
    expect(last()).toMatchObject({ state: "ready", severity: "major" });
  });

  it("drops an answer that arrives after a newer request (no stale badge)", async () => {
    const resolvers: ((v: typeof MINOR | typeof MAJOR) => void)[] = [];
    const { pv, last } = setup(() => new Promise((res) => { resolvers.push(res); }));
    pv.request({ a: 1 });
    await vi.advanceTimersByTimeAsync(400);       // request 1 is in flight
    pv.request({ a: 2 });
    await vi.advanceTimersByTimeAsync(400);       // request 2 is in flight
    resolvers[1](MAJOR);                          // the newer one answers first
    await vi.advanceTimersByTimeAsync(0);
    expect(last()).toMatchObject({ state: "ready", severity: "major" });
    resolvers[0](MINOR);                          // the older one limps in
    await vi.advanceTimersByTimeAsync(0);
    expect(last()).toMatchObject({ state: "ready", severity: "major" });
  });

  it("says it cannot check instead of leaving a stale badge", async () => {
    let fail = false;
    const { pv, last } = setup(async () => { if (fail) throw Object.assign(new Error("x"), { code: "NETWORK" }); return MINOR; });
    pv.request({}); await vi.advanceTimersByTimeAsync(400);
    expect(last()).toMatchObject({ state: "ready" });
    fail = true;
    pv.request({ again: 1 }); await vi.advanceTimersByTimeAsync(400);
    expect(last()).toEqual({ state: "error", code: "NETWORK" });
  });

  it("idle() cancels a pending check", async () => {
    const fetchPreview = vi.fn(async () => MINOR);
    const { pv, last } = setup(fetchPreview);
    pv.request({}); pv.idle();
    await vi.advanceTimersByTimeAsync(1000);
    expect(fetchPreview).not.toHaveBeenCalled();
    expect(last()).toEqual({ state: "idle" });
  });
});
