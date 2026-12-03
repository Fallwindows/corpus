import "fake-indexeddb/auto";
import { describe, expect, it } from "vitest";
import { defaultSaver, prefetchAllowed, saverOn } from "@/lib/dataSaver";
import { isLateAccepted, MemoryStore, Outbox, type TransportResult } from "@/lib/outbox";
import { NOTE_MAX, packReason, unpackReason } from "@/lib/reasons";

function outboxWith(results: TransportResult[]) {
  const q = [...results];
  const ob = new Outbox(new MemoryStore(), async () => q.shift()!, { now: () => 1_000, sleep: async () => {} });
  const entry = ob.create({ workerId: "w", kind: "submit", taskRef: "t1", path: "/v1/tasks/t1/submit", body: { lease_token: 3 } });
  return { ob, entry };
}

describe("late submit (outbox)", () => {
  it("a late-accepted submit is a success, flagged late", async () => {
    const { ob, entry } = outboxWith([{ type: "ok", status: 200, body: { label_id: "x", next_state: "approved", late: true }, replayed: false }]);
    const o = await ob.send(entry);
    expect(o).toMatchObject({ type: "done", late: true });
    expect(await ob.pending()).toHaveLength(0);
  });

  it("an in-time submit is not late, and a background flush reports the late one to listeners", async () => {
    const { ob, entry } = outboxWith([
      { type: "retry", error: "network: offline" },
      { type: "ok", status: 200, body: { late: true }, replayed: false },
    ]);
    const heard: boolean[] = [];
    ob.onOutcome((o) => { if (o.type === "done") heard.push(o.late); });
    expect((await ob.send(entry)).type).toBe("queued");
    const out = await ob.flush({ force: true });
    expect(out[0]).toMatchObject({ type: "done", late: true });
    expect(heard).toEqual([true]);
    expect(isLateAccepted({ late: false })).toBe(false);
    expect(isLateAccepted(null)).toBe(false);
  });

  it("a refusal (someone else took the task) is failed with the code, not retried", async () => {
    const { ob, entry } = outboxWith([{ type: "fail", status: 409, code: "LEASE_MISMATCH", message: "lease mismatch" }]);
    const o = await ob.send(entry);
    expect(o).toMatchObject({ type: "failed", status: 409, code: "LEASE_MISMATCH" });
    expect(await ob.pending()).toHaveLength(0);
  });
});

describe("data saver", () => {
  it("defaults on for saveData or a slow link, off otherwise or when unknown", () => {
    expect(defaultSaver({ saveData: true })).toBe(true);
    expect(defaultSaver({ effectiveType: "2g" })).toBe(true);
    expect(defaultSaver({ effectiveType: "4g" })).toBe(false);
    expect(defaultSaver(undefined)).toBe(false);
  });
  it("a stored choice wins over the default", () => {
    expect(saverOn("0", { saveData: true })).toBe(false);
    expect(saverOn("1", { effectiveType: "4g" })).toBe(true);
    expect(saverOn(null, { saveData: true })).toBe(true);
  });
  it("with the saver on, prefetch only on an unmetered link; unknown counts as metered", () => {
    expect(prefetchAllowed(false, { type: "cellular" })).toBe(true);
    expect(prefetchAllowed(true, { type: "wifi" })).toBe(true);
    expect(prefetchAllowed(true, { type: "ethernet" })).toBe(true);
    expect(prefetchAllowed(true, { type: "cellular" })).toBe(false);
    expect(prefetchAllowed(true, {})).toBe(false);
    expect(prefetchAllowed(true, undefined)).toBe(false);
  });
});

describe("reject reason packing", () => {
  it("round-trips one chip and a short note as `chip: note` (what the server reads)", () => {
    const r = packReason("wrong_class", "  left one\nis a calf ");
    expect(r).toBe("wrong_class: left one is a calf");
    expect(unpackReason(r)).toEqual({ chips: ["wrong_class"], note: "left one is a calf" });
  });
  it("chip only, a cap on the note, and old plain-sentence reasons read as a note", () => {
    expect(packReason("other", "")).toBe("other");
    expect(packReason("other", "x".repeat(500)).length).toBe("other: ".length + NOTE_MAX);
    expect(unpackReason("Box 2 is a cow")).toEqual({ chips: [], note: "Box 2 is a cow" });
    expect(unpackReason(null)).toEqual({ chips: [], note: "" });
  });
});
