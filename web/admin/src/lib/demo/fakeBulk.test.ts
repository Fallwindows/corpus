import { beforeEach, describe, expect, it } from "vitest";
import { handleDemoApi } from "./fakeApi";

const ADMIN = "00000000-0000-4000-8000-0000000000ad";
async function call(method: string, p: string, body?: unknown, headers: Record<string, string> = {}) {
  const res = await handleDemoApi(new Request(`http://demo/api${p}`, {
    method, body: body === undefined ? undefined : JSON.stringify(body),
    headers: { "X-Admin": "1", "X-Worker-Id": ADMIN, "Content-Type": "application/json", ...headers },
  }), p.split("?")[0]);
  const text = await res.text();
  return { status: res.status, headers: res.headers, json: text ? JSON.parse(text) : null };
}
const dry = (filter: Record<string, unknown>, choice = "uphold") => call("POST", "/v1/admin/decisions/bulk", { filter, choice, dry_run: true });
const queue = async (kind: string) => (await call("GET", `/v1/admin/decisions?kind=${kind}&limit=1`)).json.queue_size as number;

beforeEach(async () => { await call("POST", "/__dev/reset"); });

describe("demo bulk dry run (decisions.md #84)", () => {
  it("counts, previews the first 6 cards and writes nothing; no key, note or expected_count needed", async () => {
    const before = await queue("review_reject");
    const r = await dry({ kind: "review_reject" });
    expect(r.status).toBe(200);
    expect(r.json).toMatchObject({ count: before, capped: false, dry_run: true, resolved: 0, replayed: 0, failed: 0, items: [] });
    expect(r.json.preview.length).toBe(Math.min(6, before));
    expect(r.json.preview.every((c: { audit: boolean }) => !c.audit)).toBe(true);
    expect(await queue("review_reject")).toBe(before);
    expect((await dry({ kind: "review_reject" })).json.count).toBe(before); // nothing changed between two runs
  });
  it("counts a class pair exactly (the queue's own count cannot)", async () => {
    const all = (await dry({ kind: "disagreement" }, "both_fine")).json.count;
    const pair = (await dry({ kind: "disagreement", class_pair: "calf:cow" }, "both_fine")).json;
    expect(pair.count).toBeGreaterThan(0);
    expect(pair.count).toBeLessThan(all);
    expect(pair.preview.every((c: { class_pairs: string[] }) => c.class_pairs.includes("calf:cow"))).toBe(true);
    expect((await dry({ kind: "disagreement", class_pair: "bad" }, "both_fine")).status).toBe(422);
  });
  it("is capped over 200: count 201, capped true, and a real run is refused", async () => {
    await call("POST", "/__dev/flood", { n: 210, kind: "review_reject" });
    const r = (await dry({ kind: "review_reject" })).json;
    expect(r).toMatchObject({ count: 201, capped: true });
    expect(r.preview).toHaveLength(6);
    const real = await call("POST", "/v1/admin/decisions/bulk", { filter: { kind: "review_reject" }, choice: "uphold", note: "x", expected_count: 200 }, { "Idempotency-Key": "k" });
    expect(real.status).toBe(409);
  });
  it("still needs a key, a note and a count for a real run, and the count must match", async () => {
    const body = { filter: { kind: "recheck_fail" }, choice: "uphold", note: "n", expected_count: 4 };
    expect((await call("POST", "/v1/admin/decisions/bulk", body)).status).toBe(400);
    expect((await call("POST", "/v1/admin/decisions/bulk", { ...body, note: "" }, { "Idempotency-Key": "a" })).status).toBe(422);
    const stale = await call("POST", "/v1/admin/decisions/bulk", { ...body, expected_count: 3 }, { "Idempotency-Key": "b" });
    expect(stale.json.error.message).toMatch(/bulk count is 4, expected 3/);
    const ok = await call("POST", "/v1/admin/decisions/bulk", body, { "Idempotency-Key": "c" });
    expect(ok.json).toMatchObject({ count: 4, resolved: 4 });
    expect(await queue("recheck_fail")).toBe(0);
  });
});

describe("demo suggestions", () => {
  it("serves a gold near miss and a 95%+ reviewer card with a suggestion, and none on the audit card", async () => {
    const cards = (await call("GET", "/v1/admin/decisions?limit=50")).json.cards;
    const sug = (c: { suggestion: { choice: string } | null }) => c.suggestion?.choice;
    expect(cards.some((c: { card_type: string; suggestion: { choice: string } }) => c.card_type === "gold_fail" && sug(c) === "pass_them")).toBe(true);
    expect(cards.some((c: { card_type: string; suggestion: { choice: string } }) => c.card_type === "review_reject" && sug(c) === "uphold" && !c.suggestion.choice.includes(" "))).toBe(true);
    for (const c of cards.filter((x: { audit: boolean }) => x.audit)) expect(c.suggestion).toBeNull();
  });
  it("reports the suggestion accuracy fields on the resolve stats", async () => {
    const s = (await call("GET", "/v1/admin/stats/resolve")).json;
    expect(s).toMatchObject({ suggestions_made: expect.any(Number), suggestions_matched: expect.any(Number) });
    expect(s.suggestion_accuracy).toBeCloseTo(s.suggestions_matched / s.suggestions_made, 2);
    expect(s).toHaveProperty("suggestion_accuracy_hidden");
  });
});
