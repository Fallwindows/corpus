import { beforeEach, describe, expect, it } from "vitest";
import { DEMO_PROJECTS, handleDemoApi } from "./fakeApi";

const ADMIN = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const PID = DEMO_PROJECTS[0].project_id;

async function call(method: string, path: string, body?: unknown, headers: Record<string, string> = {}) {
  const req = new Request(`http://demo/api${path}`, {
    method, body: body === undefined ? undefined : JSON.stringify(body),
    headers: { "X-Admin": "1", "X-Worker-Id": ADMIN, "Content-Type": "application/json", ...headers },
  });
  const res = await handleDemoApi(req, path.split("?")[0]);
  const text = await res.text();
  return { status: res.status, headers: res.headers, json: text ? JSON.parse(text) : null };
}

beforeEach(async () => { await call("POST", "/__dev/reset"); });

describe("demo admin projects (decisions.md #51)", () => {
  it("creates a draft project, replays by key and lists it", async () => {
    const body = { name: "Fence posts", schema_id: "bbox", schema_version: 1,
                   classes: [{ id: "post", label_en: "Post", label_es: "Poste", color: "#123456" }] };
    const a = await call("POST", "/v1/admin/projects", body, { "Idempotency-Key": "k1" });
    expect(a.status).toBe(200);
    expect(a.json).toMatchObject({ status: "draft", comparer: "bbox_iou", config_version: 1 });
    const b = await call("POST", "/v1/admin/projects", body, { "Idempotency-Key": "k1" });
    expect(b.headers.get("idempotent-replay")).toBe("true");
    expect(b.json.project_id).toBe(a.json.project_id);
    expect((await call("POST", "/v1/admin/projects", { ...body, name: "x" }, { "Idempotency-Key": "k1" })).status).toBe(409);
    expect((await call("POST", "/v1/admin/projects", { ...body, schema_id: "nope" }, { "Idempotency-Key": "k2" })).status).toBe(422);
    const list = await call("GET", "/v1/admin/projects?status=draft");
    expect(list.json.map((p: { project_id: string }) => p.project_id)).toEqual([a.json.project_id]);
  });

  it("enforces the patch rules", async () => {
    const patch = (b: unknown) => call("PATCH", `/v1/admin/projects/${PID}`, b);
    expect((await patch({ schema_id: "segment" })).status).toBe(422);
    expect((await patch({ trial_size: 5 })).json.error.code).toBe("INVALID_STATE");     // active project
    expect((await patch({ status: "draft" })).json.error.code).toBe("INVALID_STATE");
    const ok = await patch({ instructions_md: "New text" });
    expect(ok.json.config_version).toBe(2);
    expect((await patch({ instructions_md: "New text" })).json.config_version).toBe(2);  // no-op
    expect((await patch({ name: "y", expected_config_version: 1 })).status).toBe(409);
    const cls = DEMO_PROJECTS[0].classes;
    expect((await patch({ classes: [cls[0]] })).json.error.code).toBe("CLASS_IN_USE");
    const renamed = await patch({ classes: [{ ...cls[1], label_es: "Ternero" }, cls[0]] });
    expect(renamed.json.classes[0].label_es).toBe("Ternero");
  });

  it("hands out class-example and gold upload tickets", async () => {
    for (let i = 0; i < 3; i++) {
      const t = await call("POST", `/v1/admin/projects/${PID}/class-examples`,
                           { class_id: "calf", kind: "positive", content_type: "image/webp" });
      expect(t.status).toBe(200);
      expect(t.json.method).toBe("PUT");
    }
    expect((await call("POST", `/v1/admin/projects/${PID}/class-examples`,
                       { class_id: "calf", kind: "positive", content_type: "image/webp" })).status).toBe(409);
    const g = await call("POST", `/v1/admin/projects/${PID}/gold-uploads`, {
      filename: "a.JPG", content_type: "image/jpeg", sha256: "c".repeat(64),
      gold_answer: { boxes: [{ x: 1, y: 1, w: 2, h: 2, cls: "cow" }] } });
    expect(g.json.key).toBe(`gold/${PID}/${"c".repeat(64)}.jpg`);
    expect(g.json.headers["x-amz-meta-sha256"]).toBe("c".repeat(64));
    expect((await call("POST", `/v1/admin/projects/${PID}/gold-uploads`, {
      filename: "a.jpg", content_type: "image/jpeg", sha256: "c".repeat(64),
      gold_answer: { boxes: [{ x: 1, y: 1, w: 2, h: 2, cls: "horse" }] } })).status).toBe(422);
  });
});

describe("demo resolutions (decisions.md #53, #54)", () => {
  async function disputes() {
    return (await call("GET", "/v1/admin/disputes")).json as { dispute_ref: string; kind: string }[];
  }
  const resolve = (ref: string, body: unknown, key: string) =>
    call("POST", `/v1/admin/disputes/${ref}/resolve`, body, { "Idempotency-Key": key });

  it("accept_correction only on a dispute carrying a correction", async () => {
    const ds = await disputes();
    const results = await Promise.all(ds.filter((d) => d.kind === "review_rejected")
      .map((d, i) => resolve(d.dispute_ref, { resolution: "accept_correction" }, `ac${i}`)));
    expect(results.some((r) => r.status === 200 && r.json.task_state === "approved")).toBe(true);
    expect(results.some((r) => r.status === 422)).toBe(true);
  });

  it("gold_wrong only with approve on a gold_failed dispute", async () => {
    const ds = await disputes();
    const gold = ds.find((d) => d.kind === "gold_failed")!;
    const other = ds.find((d) => d.kind === "review_rejected")!;
    expect((await resolve(gold.dispute_ref, { resolution: "reject", gold_wrong: true }, "g1")).status).toBe(422);
    expect((await resolve(other.dispute_ref, { resolution: "approve", gold_wrong: true }, "g2")).status).toBe(422);
    const ok = await resolve(gold.dispute_ref, { resolution: "approve", gold_wrong: true }, "g3");
    expect(ok.json.task_state).toBe("approved");
  });
});

describe("demo Rapid Resolve routes (contract: openapi.yaml, behavior.md 6a)", () => {
  type Card = { card_ref: string; card_type: string; state: string; audit: boolean; dispute_refs: string[]; choices: { id: string; key: string; requires_note: boolean }[];
    labels: { worker?: { worker_id: string } }[]; suggestion: unknown; comparison: unknown };
  const list = async (qs = "", headers: Record<string, string> = {}) =>
    (await call("GET", `/v1/admin/decisions?${qs}`, undefined, headers)).json as { cards: Card[]; queue_size: number };
  const resolve = (ref: string, body: unknown, key: string, headers: Record<string, string> = {}) =>
    call("POST", `/v1/admin/decisions/${ref}/resolve`, body, { "Idempotency-Key": key, ...headers });
  const first = async (type: string) => (await list(`kind=${type}&limit=50`)).cards.find((c) => !c.audit)!;

  it("serves one card per decision, covering every card type, oldest first", async () => {
    const { cards, queue_size } = await list("limit=50");
    const types = new Set(cards.map((c) => c.card_type));
    expect([...types].sort()).toEqual(["disagreement", "gold_fail", "major_fix", "recheck_fail", "review_reject"]);
    expect(cards.filter((c) => c.card_type === "disagreement").every((c) => c.dispute_refs.length === 2)).toBe(true);
    expect(queue_size).toBe(cards.filter((c) => !c.audit).length);
    expect(cards[0].audit).toBe(true); // audit cards come first
    expect(cards.find((c) => c.card_type === "gold_fail" && c.suggestion)).toBeTruthy();
    expect(cards.filter((c) => c.audit).every((c) => c.suggestion === null && c.state === "resolved")).toBe(true);
  });

  it("422 on bad query, 403 for non-admins", async () => {
    expect((await call("GET", "/v1/admin/decisions?order=sideways")).status).toBe(422);
    expect((await call("GET", "/v1/admin/decisions?limit=51")).status).toBe(422);
    expect((await call("GET", "/v1/admin/decisions", undefined, { "X-Admin": "0" })).status).toBe(403);
  });

  it("orders by labeler: one labeler's cards are back to back", async () => {
    const { cards } = await list("order=labeler&limit=50");
    const ids = cards.filter((c) => !c.audit).map((c) => c.labels[0].worker!.worker_id);
    const seen = new Set<string>();
    let prev = "";
    for (const id of ids) {
      if (id !== prev) { expect(seen.has(id)).toBe(false); seen.add(id); }
      prev = id;
    }
  });

  it("resolves every dispute behind a pair with one choice, then 409s the second resolver", async () => {
    const c = await first("disagreement");
    const body = { choice: "a_right", reasons: [], note: null, decision_ms: 900, mode: "rapid", suggestion_shown: null, suggestion_accepted: null };
    const ok = await resolve(c.card_ref, body, "k1");
    expect(ok.status).toBe(200);
    expect(ok.json.results.map((r: { task_state: string }) => r.task_state)).toEqual(["approved", "rejected"]);
    const again = await resolve(c.card_ref, body, "k1");
    expect(again.headers.get("idempotent-replay")).toBe("true");
    const second = await resolve(c.card_ref, body, "k2-other-browser");
    expect(second.status).toBe(409);
    expect(second.json.error.code).toBe("INVALID_STATE");
    expect((await resolve(c.card_ref, { ...body, choice: "b_right" }, "k1")).json.error.code).toBe("IDEMPOTENCY_CONFLICT");
    const gone = await list("limit=50");
    expect(gone.cards.find((x) => x.card_ref === c.card_ref)).toBeUndefined();
  });

  it("422 for a choice that does not fit the card, and for a missing required note", async () => {
    const c = await first("gold_fail");
    const b = (o: object) => ({ reasons: [], decision_ms: 1, mode: "rapid", ...o });
    expect((await resolve(c.card_ref, b({ choice: "uphold" }), "x1")).status).toBe(422);
    expect((await resolve(c.card_ref, b({ choice: "gold_wrong" }), "x2")).status).toBe(422);
    const ok = await resolve(c.card_ref, b({ choice: "gold_wrong", note: "Gold box misses the calf." }), "x3");
    expect(ok.status).toBe(200);
    expect(ok.json.results[0].task_state).toBe("approved");
    const major = await first("major_fix");
    expect((await resolve(major.card_ref, b({ choice: "both_wrong" }), "x4")).status).toBe(422);
    expect((await resolve(major.card_ref, b({ choice: "use_correction" }), "x5")).json.results[0].task_state).toBe("approved");
  });

  it("403 when the caller is the labeler on the card, and the card never appears in their queue", async () => {
    const c = await first("review_reject");
    const labeler = c.labels[0].worker!.worker_id;
    const own = await list("limit=50", { "X-Worker-Id": labeler });
    expect(own.cards.find((x) => x.card_ref === c.card_ref)).toBeUndefined();
    const r = await resolve(c.card_ref, { choice: "uphold", reasons: [], decision_ms: 1, mode: "rapid" }, "own", { "X-Worker-Id": labeler });
    expect(r.status).toBe(403);
    expect(r.json.error.code).toBe("WORKER_NOT_ALLOWED");
  });

  it("holds hide a card from other admins, not from the holder", async () => {
    const c = await first("recheck_fail");
    const other = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
    expect((await call("POST", `/v1/admin/decisions/${c.card_ref}/hold`)).json.held).toBe(true);
    expect((await call("POST", `/v1/admin/decisions/${c.card_ref}/hold`, undefined, { "X-Worker-Id": other })).json).toMatchObject({ held: false, held_by: ADMIN });
    expect((await list("limit=50", { "X-Worker-Id": other })).cards.find((x) => x.card_ref === c.card_ref)).toBeUndefined();
    expect((await list("limit=50")).cards.find((x) => x.card_ref === c.card_ref)).toBeTruthy();
    expect((await call("POST", "/v1/admin/decisions/nope/hold")).status).toBe(404);
  });

  it("an audit card records only the answer", async () => {
    const audit = (await list("limit=50")).cards.find((x) => x.audit)!;
    // without audit:true a resolved card is a plain 409, so a collision is never mistaken for an audit answer
    expect((await resolve(audit.card_ref, { choice: "uphold", reasons: [], decision_ms: 1, mode: "rapid" }, "au0")).status).toBe(409);
    const r = await resolve(audit.card_ref, { choice: "uphold", reasons: [], decision_ms: 1, mode: "rapid", audit: true }, "au1");
    expect(r.json).toMatchObject({ audit_recorded: true, results: [] });
    // audit:true on a card that is not an audit card is refused
    const plain = await first("review_reject");
    expect((await resolve(plain.card_ref, { choice: "uphold", reasons: [], decision_ms: 1, mode: "rapid", audit: true }, "au2")).status).toBe(409);
    expect((await list("limit=50")).cards.find((x) => x.card_ref === audit.card_ref)).toBeUndefined();
  });

  it("bulk: count must match, note required, disagreement takes only both_fine / both_wrong", async () => {
    const n = (await list("kind=review_reject&limit=1")).queue_size;
    const req = (o: object, key: string) => call("POST", "/v1/admin/decisions/bulk", { filter: { kind: "review_reject" }, choice: "uphold", note: "Reviewer was right all week.", expected_count: n, ...o }, { "Idempotency-Key": key });
    const mismatch = await req({ expected_count: n + 1 }, "b1");
    expect(mismatch.status).toBe(409);
    expect(mismatch.json.error.message).toBe(`bulk count is ${n}, expected ${n + 1}`);
    expect((await req({ note: "" }, "b2")).status).toBe(422);
    expect((await call("POST", "/v1/admin/decisions/bulk", { filter: { kind: "disagreement" }, choice: "a_right", note: "x", expected_count: 1 }, { "Idempotency-Key": "b3" })).status).toBe(422);
    const ok = await req({}, "b4");
    expect(ok.status).toBe(200);
    expect(ok.json).toMatchObject({ count: n, resolved: n, failed: 0 });
    expect((await list("kind=review_reject")).queue_size).toBe(0);
  });

  it("dispute detail and the resolved list (newest first, keyset pages)", async () => {
    const open = (await call("GET", "/v1/admin/disputes")).json as { dispute_ref: string; card_ref: string }[];
    expect(open[0].card_ref).toMatch(/^c[0-9a-f]{35}$/);
    const d = await call("GET", `/v1/admin/disputes/${open[0].dispute_ref}`);
    expect(d.json.card.dispute_refs).toContain(open[0].dispute_ref);
    expect((await call("GET", "/v1/admin/disputes/d000nope")).status).toBe(404);
    const p1 = await call("GET", "/v1/admin/disputes?state=resolved&limit=4");
    expect(p1.json.items).toHaveLength(4);
    expect(p1.json.next_cursor).toBeTruthy();
    const p2 = await call("GET", `/v1/admin/disputes?state=resolved&limit=50&cursor=${p1.json.next_cursor}`);
    expect(p2.json.next_cursor).toBeNull();
    const all = [...p1.json.items, ...p2.json.items] as { resolved_at: string }[];
    expect(all.map((x) => x.resolved_at)).toEqual([...all.map((x) => x.resolved_at)].sort().reverse());
    expect((await call("GET", "/v1/admin/disputes?cursor=o1")).status).toBe(422);
  });

  it("stats/resolve", async () => {
    const st = (await call("GET", "/v1/admin/stats/resolve")).json;
    expect(st.queue.total).toBeGreaterThan(10);
    expect(st.admin_agreement_rate).toBeGreaterThan(0.5);
  });
});
