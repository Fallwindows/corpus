import "fake-indexeddb/auto";
import { IDBFactory } from "fake-indexeddb";
import { describe, expect, it } from "vitest";
import { IdbStore } from "@/lib/idbStore";
import {
  backoffMs, MemoryStore, newIdempotencyKey, Outbox, parseRetryAfter,
  type OutboxEntry, type OutboxStore, type TransportResult,
} from "@/lib/outbox";

/** Scripted transport: records every attempt (key + body) and replays canned results. */
function scripted(results: (TransportResult | Error)[]) {
  const calls: { key: string; body: string; path: string }[] = [];
  const transport = async (e: OutboxEntry): Promise<TransportResult> => {
    calls.push({ key: e.key, body: e.body, path: e.path });
    const r = results.shift();
    if (!r) throw new Error("no scripted result left");
    if (r instanceof Error) throw r;
    return r;
  };
  return { calls, transport };
}

const OK: TransportResult = { type: "ok", status: 200, body: { label_id: "x" }, replayed: false };
const S503 = (retryAfterMs?: number): TransportResult => ({ type: "retry", status: 503, retryAfterMs, error: "UNAVAILABLE" });
const OFFLINE: TransportResult = { type: "retry", error: "network: TypeError: Failed to fetch" };

function clock(start = 1_000_000) {
  let t = start;
  const slept: number[] = [];
  return {
    now: () => t,
    advance: (ms: number) => { t += ms; },
    sleep: async (ms: number) => { slept.push(ms); t += ms; },
    slept,
  };
}

function make(store: OutboxStore, results: (TransportResult | Error)[], extra = {}) {
  const c = clock();
  const s = scripted(results);
  const ob = new Outbox(store, s.transport, { now: c.now, sleep: c.sleep, random: () => 0.5, ...extra });
  const entry = ob.create({ workerId: "w1", kind: "submit", taskRef: "t1", path: "/v1/tasks/t1/submit", body: { lease_token: 3, payload: { boxes: [] } } });
  return { ob, c, s, entry };
}

describe("parseRetryAfter / backoff", () => {
  it("parses seconds and HTTP dates", () => {
    expect(parseRetryAfter("1")).toBe(1000);
    expect(parseRetryAfter("2.5")).toBe(2500);
    expect(parseRetryAfter(new Date(10_000).toUTCString(), 4_000)).toBe(6_000);
    expect(parseRetryAfter(null)).toBeUndefined();
    expect(parseRetryAfter("soon")).toBeUndefined();
  });
  it("backs off exponentially, honours Retry-After as a floor, and caps", () => {
    const o = { baseDelayMs: 1000, maxDelayMs: 60_000, random: () => 1 };
    expect(backoffMs(1, undefined, o)).toBe(1000);
    expect(backoffMs(3, undefined, o)).toBe(4000);
    expect(backoffMs(1, 5000, o)).toBe(5000);
    expect(backoffMs(30, undefined, o)).toBe(60_000);
  });
  it("generates distinct v4 uuids", () => {
    const a = newIdempotencyKey(), b = newIdempotencyKey();
    expect(a).not.toBe(b);
    expect(a).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  });
});

describe("Outbox.send", () => {
  it("persists before the first attempt and removes on success", async () => {
    const store = new MemoryStore();
    let seenInStore = false;
    const ob = new Outbox(store, async (e) => { seenInStore = !!(await store.get(e.key)); return OK; });
    const e = ob.create({ workerId: "w", kind: "submit", taskRef: "t", path: "/p", body: { a: 1 } });
    const r = await ob.send(e);
    expect(seenInStore).toBe(true);
    expect(r.type).toBe("done");
    expect(await store.all()).toHaveLength(0);
  });

  it("retries a 503 with the SAME key and byte-identical body, waiting at least Retry-After", async () => {
    const { ob, c, s, entry } = make(new MemoryStore(), [S503(2000), S503(1000), OK]);
    const r = await ob.send(entry);
    expect(r.type).toBe("done");
    expect(s.calls).toHaveLength(3);
    expect(new Set(s.calls.map((x) => x.key))).toEqual(new Set([entry.key]));
    expect(new Set(s.calls.map((x) => x.body))).toEqual(new Set([entry.body]));
    expect(c.slept[0]).toBeGreaterThanOrEqual(2000);
  });

  it("calls onRetry while backing off inline", async () => {
    const { ob, entry } = make(new MemoryStore(), [S503(100), OK]);
    let retries = 0;
    await ob.send(entry, { onRetry: () => retries++ });
    expect(retries).toBe(1);
  });

  it("offline: returns 'queued' at once (no inline waiting) and keeps the entry", async () => {
    const store = new MemoryStore();
    const { ob, c, entry } = make(store, [OFFLINE]);
    const r = await ob.send(entry);
    expect(r.type).toBe("queued");
    expect(c.slept).toHaveLength(0);
    const [kept] = await store.all();
    expect(kept.key).toBe(entry.key);
    expect(kept.attempts).toBe(1);
    expect(kept.nextAttemptAt).toBeGreaterThan(c.now());
  });

  it("a thrown transport error counts as offline", async () => {
    const { ob, entry } = make(new MemoryStore(), [new TypeError("Failed to fetch")]);
    expect((await ob.send(entry)).type).toBe("queued");
  });

  it("gives up inline after N attempts but keeps the entry queued", async () => {
    const store = new MemoryStore();
    const { ob, s, entry } = make(store, [S503(), S503(), S503()], { inlineAttempts: 3 });
    const r = await ob.send(entry);
    expect(r.type).toBe("queued");
    expect(s.calls).toHaveLength(3);
    expect(await store.all()).toHaveLength(1);
  });

  it("terminal 409 (lease lost) removes the entry and reports the code", async () => {
    const store = new MemoryStore();
    const { ob, entry } = make(store, [{ type: "fail", status: 409, code: "LEASE_EXPIRED", message: "lease expired" }]);
    const r = await ob.send(entry);
    expect(r).toMatchObject({ type: "failed", status: 409, code: "LEASE_EXPIRED" });
    expect(await store.all()).toHaveLength(0);
  });

  it("an idempotent replay counts as success", async () => {
    const { ob, entry } = make(new MemoryStore(), [{ type: "ok", status: 200, body: {}, replayed: true }]);
    expect(await ob.send(entry)).toMatchObject({ type: "done", replayed: true });
  });
});

describe("Outbox.flush (offline -> online)", () => {
  it("re-sends the queued entry with the same key once due, then empties", async () => {
    const store = new MemoryStore();
    const { ob, c, s, entry } = make(store, [OFFLINE, OFFLINE, OK]);
    await ob.send(entry);
    // not yet due: flush does nothing
    expect(await ob.flush()).toHaveLength(0);
    // still offline
    c.advance(120_000);
    expect((await ob.flush())[0].type).toBe("queued");
    // back online (force = the 'online' event)
    const outcomes: string[] = [];
    ob.onOutcome((o) => outcomes.push(o.type));
    const r = await ob.flush({ force: true });
    expect(r[0].type).toBe("done");
    expect(outcomes).toEqual(["done"]);
    expect(s.calls.map((x) => x.key)).toEqual([entry.key, entry.key, entry.key]);
    expect(await store.all()).toHaveLength(0);
  });

  it("flushes in creation order and isolates failures per entry", async () => {
    const store = new MemoryStore();
    const c = clock();
    const s = scripted([OFFLINE, OFFLINE, { type: "fail", status: 409, code: "LEASE_EXPIRED", message: "" }, OK]);
    const ob = new Outbox(store, s.transport, { now: c.now, sleep: c.sleep, random: () => 0 });
    const a = ob.create({ workerId: "w", kind: "submit", taskRef: "a", path: "/a", body: 1 });
    await ob.send(a);
    c.advance(1);
    const b = ob.create({ workerId: "w", kind: "decide", taskRef: "b", path: "/b", body: 2 });
    await ob.send(b);
    const r = await ob.flush({ force: true });
    expect(r.map((x) => x.type)).toEqual(["failed", "done"]);
    expect(s.calls.slice(2).map((x) => x.key)).toEqual([a.key, b.key]);
  });

  it("does not double-send an entry that is already in flight", async () => {
    const store = new MemoryStore();
    let release!: () => void;
    const gate = new Promise<void>((r) => { release = r; });
    let calls = 0;
    const ob = new Outbox(store, async () => { calls++; await gate; return OK; });
    const e = ob.create({ workerId: "w", kind: "submit", taskRef: "t", path: "/p", body: {} });
    const p1 = ob.send(e);
    await new Promise((r) => setTimeout(r, 0));
    const p2 = ob.flush({ force: true });
    release();
    await Promise.all([p1, p2]);
    expect(calls).toBe(1);
  });

  it("pending() filters by worker", async () => {
    const store = new MemoryStore();
    const ob = new Outbox(store, async () => OFFLINE);
    await ob.send(ob.create({ workerId: "w1", kind: "submit", taskRef: "t", path: "/p", body: {} }));
    await ob.send(ob.create({ workerId: "w2", kind: "submit", taskRef: "t", path: "/p", body: {} }));
    expect(await ob.pending("w1")).toHaveLength(1);
    expect(await ob.pending()).toHaveLength(2);
  });
});

describe("IdbStore (IndexedDB) durability", () => {
  it("round-trips entries and survives a new store instance (reload)", async () => {
    const factory = new IDBFactory();
    const s1 = new IdbStore(factory, "t1");
    const ob = new Outbox(s1, async () => OFFLINE);
    const e = ob.create({ workerId: "w", kind: "submit", taskRef: "t", path: "/p", body: { boxes: [{ x: 1 }] } });
    await ob.send(e);
    const s2 = new IdbStore(factory, "t1"); // "page reload"
    const all = await s2.all();
    expect(all).toHaveLength(1);
    expect(all[0].key).toBe(e.key);
    expect(all[0].body).toBe(e.body);
    // the reloaded outbox resends with the same key
    const keys: string[] = [];
    const ob2 = new Outbox(s2, async (x) => { keys.push(x.key); return OK; });
    await ob2.flush({ force: true });
    expect(keys).toEqual([e.key]);
    expect(await s2.all()).toHaveLength(0);
  });
});
