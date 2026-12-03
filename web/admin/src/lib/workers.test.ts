import { readFileSync } from "node:fs";
import path from "node:path";
import { beforeEach, describe, expect, it } from "vitest";
import { ApiError } from "./api";
import { handleDemoApi } from "./demo/fakeApi";
import { consequenceKey, makeKeyHolder, mapWorkerError, reviewerFlagged, sagaProgress, timelineKind, visibleActions } from "./workers";

const ex = JSON.parse(readFileSync(path.resolve(__dirname, "../../../../docs/contracts/workers-feedback-examples.json"), "utf8"));
const ADMIN = "00000000-0000-4000-8000-0000000000ad";

async function call(method: string, p: string, body?: unknown, headers: Record<string, string> = {}) {
  const res = await handleDemoApi(new Request(`http://demo/api${p}`, {
    method, body: body === undefined ? undefined : JSON.stringify(body),
    headers: { "X-Admin": "1", "X-Worker-Id": ADMIN, "Content-Type": "application/json", ...headers },
  }), p.split("?")[0]);
  const text = await res.text();
  return { status: res.status, headers: res.headers, json: text ? JSON.parse(text) : null };
}
const post = (id: string, body: Record<string, unknown>, key: string) => call("POST", `/v1/admin/workers/${id}/status`, body, { "Idempotency-Key": key });
const list = async (q = "") => (await call("GET", `/v1/admin/workers?${q}`)).json;
async function byStatus(status: string, nth = 0) { return (await list(`status=${status}&limit=200`)).items[nth]; }

beforeEach(async () => { await call("POST", "/__dev/reset"); });

describe("pure helpers", () => {
  it("flags reviewers under 85% over at least 20 calls", () => {
    expect(reviewerFlagged(null)).toBe(false);
    expect(reviewerFlagged({ calls: 31, upheld: 24, overturned: 7, upheld_rate: 0.774, last100_calls: 31, last100_upheld_rate: 0.774, below_threshold: true })).toBe(true);
    expect(reviewerFlagged({ calls: 10, upheld: 5, overturned: 5, upheld_rate: 0.5, last100_calls: 10, last100_upheld_rate: 0.5, below_threshold: false })).toBe(false);
    expect(reviewerFlagged({ calls: 90, upheld: 80, overturned: 10, upheld_rate: 0.89, last100_calls: 90, last100_upheld_rate: 0.89, below_threshold: false })).toBe(false);
  });
  it("shows only the actions the server allows, in a fixed order", () => {
    expect(visibleActions(["cut_off", "promote", "probation"])).toEqual(["probation", "cut_off", "promote"]);
    expect(visibleActions(undefined)).toEqual([]);
  });
  it("spells out each reinstate differently", () => {
    expect(consequenceKey("reinstate", "cut_off")).toBe("wa.c.reinstateCutOff");
    expect(consequenceKey("reinstate", "trial_failed")).toBe("wa.c.reinstateTrialFailed");
    expect(consequenceKey("cut_off", "standard")).toBe("wa.c.cut_off");
  });
  it("maps refusals: version conflict, not enough gold, saga, own id", () => {
    expect(mapWorkerError(new ApiError(409, "INVALID_STATE", "worker status_version is 4, not 3")).kind).toBe("conflict");
    expect(mapWorkerError(new ApiError(409, "INVALID_STATE", "a probation_recheck saga is already active")).kind).toBe("sagaActive");
    expect(mapWorkerError(new ApiError(409, "NOT_ENOUGH_GOLD", "only 14 left")).kind).toBe("notEnoughGold");
    expect(mapWorkerError(new ApiError(403, "WORKER_NOT_ALLOWED", "own")).kind).toBe("own");
    expect(mapWorkerError(new ApiError(503, "UNAVAILABLE", "x")).kind).toBe("unavailable");
  });
  it("reuses the idempotency key for the same request and makes a new one when it changes", () => {
    let n = 0;
    const key = makeKeyHolder(() => `k${++n}`);
    expect(key("a")).toBe("k1");
    expect(key("a")).toBe("k1");
    expect(key("b")).toBe("k2");
  });
  it("classifies timeline entries and saga progress", () => {
    expect(timelineKind({ entry_id: "1", at: "", kind: "admin_override", detail: {} })).toBe("admin");
    expect(timelineKind({ entry_id: "1", at: "", kind: "check_fail", detail: {} })).toBe("check");
    expect(sagaProgress({ saga_id: "s", kind: "probation_recheck", state: "waiting_results", queued: 18, passed: 11, failed: 2, created_at: "", updated_at: "" })).toEqual({ done: 13, total: 18, pct: 72 });
  });
});

describe("demo worker admin API (same shapes as the contract examples)", () => {
  it("serves the contract's list, detail, history and action-result keys", async () => {
    const page = await list("limit=5");
    for (const k of Object.keys(ex.worker_page.items[0])) expect(page.items[0], `list item.${k}`).toHaveProperty(k);
    const d = (await call("GET", `/v1/admin/workers/${page.items[0].worker_id}`)).json;
    for (const k of Object.keys(ex.worker_detail)) expect(d, `detail.${k}`).toHaveProperty(k);
    const h = (await call("GET", `/v1/admin/workers/${page.items[0].worker_id}/history`)).json;
    for (const k of Object.keys(ex.history)) expect(h).toHaveProperty(k);
    for (const k of Object.keys(ex.history.items[1])) if (!["task_ref", "saga_id", "saga_kind", "saga_state"].includes(k)) expect(Object.keys(h.items.find((e: { kind: string }) => e.kind === "admin_override") ?? ex.history.items[1])).toContain(k);
    const s = await byStatus("standard");
    const r = await post(s.worker_id, { action: "probation", expected_status_version: s.status_version, note: "x" }, "k-keys");
    for (const k of Object.keys(ex.status_action_result_cut_off)) expect(r.json, `result.${k}`).toHaveProperty(k);
  });

  it("seeds about 25 workers across every status, with reviewers under 85%", async () => {
    const all = (await list("limit=200")).items;
    expect(all.length).toBeGreaterThanOrEqual(25);
    expect(new Set(all.map((w: { status: string }) => w.status)).size).toBe(7);
    expect(all.filter((w: { reviewer: { below_threshold: boolean } | null }) => w.reviewer?.below_threshold).length).toBeGreaterThanOrEqual(2);
  });

  it("filters by status, country, flagged and search, and pages by keyset", async () => {
    expect((await list("status=cut_off")).items.every((w: { status: string }) => w.status === "cut_off")).toBe(true);
    expect((await list("country=CO&limit=200")).items.every((w: { country: string }) => w.country === "CO")).toBe(true);
    expect((await list("flagged=true&limit=200")).items.every((w: { flagged: boolean }) => w.flagged)).toBe(true);
    expect((await list("q=rita")).items.length).toBe(0);
    expect((await list("q=camila")).items.length).toBe(1);
    const p1 = await list("limit=10");
    expect(p1.items).toHaveLength(10);
    const p2 = await list(`limit=10&cursor=${encodeURIComponent(p1.next_cursor)}`);
    expect(p2.items[0].worker_id).not.toBe(p1.items[9].worker_id);
    expect(new Set([...p1.items, ...p2.items].map((w: { worker_id: string }) => w.worker_id)).size).toBe(20);
    expect((await call("GET", "/v1/admin/workers?status=nope")).status).toBe(422);
  });

  it("probation writes an admin override with admin and note, starts a recheck, and bumps the version", async () => {
    const s = await byStatus("standard");
    const r = await post(s.worker_id, { action: "probation", expected_status_version: s.status_version, note: "Looks sloppy" }, "k1");
    expect(r.status).toBe(200);
    expect(r.json).toMatchObject({ from_status: "standard", to_status: "probation", saga: { kind: "probation_recheck" } });
    const d = (await call("GET", `/v1/admin/workers/${s.worker_id}`)).json;
    expect(d.status_version).toBe(s.status_version + 1);
    expect(d.allowed_actions).toEqual(["cut_off"]);
    const h = (await call("GET", `/v1/admin/workers/${s.worker_id}/history`)).json;
    expect(h.items[0]).toMatchObject({ kind: "admin_override", action: "probation", admin_id: ADMIN, note: "Looks sloppy", from_status: "standard", to_status: "probation" });
  });

  it("refuses a stale status_version (409), a second recheck of the same kind, and needs a note", async () => {
    const s = await byStatus("standard");
    const stale = await post(s.worker_id, { action: "cut_off", expected_status_version: s.status_version + 5, note: "x" }, "k2");
    expect(stale).toMatchObject({ status: 409 });
    expect(stale.json.error.code).toBe("INVALID_STATE");
    expect((await post(s.worker_id, { action: "cut_off", expected_status_version: s.status_version, note: "  " }, "k3")).status).toBe(422);
    const ok = await post(s.worker_id, { action: "cut_off", expected_status_version: s.status_version, note: "bad" }, "k4");
    expect(ok.status).toBe(200);
    const again = await post(s.worker_id, { action: "probation", expected_status_version: s.status_version + 1, note: "x" }, "k5");
    expect(again.status).toBe(409); // a cut_off worker cannot go on probation
  });

  it("replays the same key and body, and rejects the same key with another body", async () => {
    const s = await byStatus("standard");
    const body = { action: "probation", expected_status_version: s.status_version, note: "n" };
    const a = await post(s.worker_id, body, "same");
    const b = await post(s.worker_id, body, "same");
    expect(b.headers.get("idempotent-replay")).toBe("true");
    expect(b.json).toEqual(a.json);
    expect((await post(s.worker_id, { ...body, note: "other" }, "same")).json.error.code).toBe("IDEMPOTENCY_CONFLICT");
  });

  it("reinstating a trial_failed worker needs fresh gold (NOT_ENOUGH_GOLD), another one succeeds", async () => {
    const failed = (await list("status=trial_failed&limit=200")).items;
    expect(failed.length).toBeGreaterThanOrEqual(2);
    const results = [];
    for (const [i, w] of failed.entries()) results.push(await post(w.worker_id, { action: "reinstate", expected_status_version: w.status_version, note: "retry" }, `kg${i}`));
    const refused = results.find((r) => r.status === 409)!;
    expect(refused.json.error.code).toBe("NOT_ENOUGH_GOLD");
    expect(refused.json.error.message).toMatch(/unseen gold/);
    const fine = results.find((r) => r.status === 200)!;
    expect(fine.json).toMatchObject({ from_status: "trial_failed", to_status: "trial" });
  });

  it("reinstating a cut-off worker says rejected work stays rejected", async () => {
    const c = await byStatus("cut_off");
    const r = await post(c.worker_id, { action: "reinstate", expected_status_version: c.status_version, note: "appeal" }, "kc");
    expect(r.json.message).toMatch(/already rejected stays rejected/);
    expect(r.json.worker).toMatchObject({ status: "standard", flagged: true });
  });

  it("promote and demote; an admin cannot act on their own worker id", async () => {
    const s = await byStatus("standard");
    const p = await post(s.worker_id, { action: "promote", expected_status_version: s.status_version, note: "good" }, "kp");
    expect(p.json.to_status).toBe("reviewer");
    const d = await post(s.worker_id, { action: "demote", expected_status_version: s.status_version + 1, note: "back" }, "kd");
    expect(d.json).toMatchObject({ to_status: "standard", worker: { flagged: true } });
    await call("POST", "/v1/admin/workers", { worker_id: ADMIN, display_name: "Me" });
    const own = await post(ADMIN, { action: "cut_off", expected_status_version: 1, note: "x" }, "ko");
    expect(own.status).toBe(403);
  });
});
