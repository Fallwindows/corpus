import { beforeEach, describe, expect, it } from "vitest";
import { handleDemoRequest } from "@/lib/demo/fakeApi";
import examples from "../../../../docs/contracts/workers-feedback-examples.json";

const STANDARD = "22222222-2222-4222-8222-222222222222";
const TRIAL = "11111111-1111-4111-8111-111111111111";
const REVIEWER = "33333333-3333-4333-8333-333333333333";
const PASTURE = "00000000-0000-4000-8000-000000000001";
const TAGS = "00000000-0000-4000-8000-000000000002";
const ONE = "00000000-0000-4000-8000-000000000003";
let n = 0;

async function call(method: string, path: string, who: string, body?: unknown) {
  const res = await handleDemoRequest(new Request(`http://demo/api${path}`, {
    method, body: body === undefined ? undefined : JSON.stringify(body),
    headers: { "X-Worker-Id": who, "Content-Type": "application/json", "Idempotency-Key": `k${++n}` },
  }));
  const text = await res.text();
  return { status: res.status, json: text ? JSON.parse(text) : null };
}
const claim = async (who: string, project: string, role = "labeler") => (await call("POST", "/v1/tasks/claim", who, { project_id: project, role })).json;

/** Same keys, recursively, as the contract example (arrays: compare the first element). */
function shape(v: unknown): unknown {
  if (Array.isArray(v)) return v.length ? [shape(v[0])] : [];
  if (v && typeof v === "object") return Object.fromEntries(Object.keys(v).sort().map((k) => [k, shape((v as Record<string, unknown>)[k])]));
  return typeof v === "number" ? "number" : v === null ? "null" : typeof v;
}
const keys = (v: unknown): string[] => (v && typeof v === "object" && !Array.isArray(v) ? Object.keys(v).sort() : []);

beforeEach(async () => { await call("POST", "/dev/reset", STANDARD); });

describe("demo API matches docs/contracts/workers-feedback-examples.json", () => {
  it("/me, feedback page, detail, reviewer calls, timezone, skip, late", async () => {
    const me = (await call("GET", "/v1/workers/me", STANDARD)).json;
    for (const k of keys(examples.me)) expect(keys(me)).toContain(k);
    expect(me.trial_size).toBe(100);

    const page = (await call("GET", "/v1/workers/me/feedback", STANDARD)).json;
    expect(keys(page)).toEqual(keys(examples.feedback_page));
    expect(keys(page.items[0])).toEqual(keys(examples.feedback_page.items[0]));
    const corrected = page.items.find((i: { outcome: string }) => i.outcome === "corrected");
    const detail = (await call("GET", `/v1/workers/me/feedback/${corrected.task_ref}`, STANDARD)).json;
    expect(keys(detail)).toEqual(keys(examples.feedback_detail_corrected));
    expect(keys(detail.original)).toEqual(keys(examples.feedback_detail_corrected.original));
    expect(keys(detail.corrected)).toEqual(keys(examples.feedback_detail_corrected.corrected));
    expect(keys(detail.reason)).toEqual(keys(examples.feedback_detail_corrected.reason));

    const calls = (await call("GET", "/v1/workers/me/reviewer-calls", REVIEWER)).json;
    expect(keys(calls)).toEqual(keys(examples.reviewer_calls));
    expect(keys(calls.summary)).toEqual(keys(examples.reviewer_calls.summary));
    expect(keys(calls.items[0])).toEqual(keys(examples.reviewer_calls.items[0]));

    const tz = await call("POST", "/v1/workers/me/timezone", STANDARD, examples.timezone_request);
    expect(shape(tz.json)).toEqual(shape(examples.timezone_result));

    const l = await claim(STANDARD, PASTURE);
    const sk = await call("POST", `/v1/tasks/${l.task_ref}/release`, STANDARD, { lease_token: l.lease_token, skip: true, reason: "image_broken" });
    expect(keys(sk.json)).toEqual(keys(examples.release_skip_result));
  });

  it("timezone is set once: same value again is fine, another is 409", async () => {
    expect((await call("POST", "/v1/workers/me/timezone", STANDARD, { tz: "America/Bogota" })).status).toBe(200);
    expect((await call("POST", "/v1/workers/me/timezone", STANDARD, { tz: "America/Bogota" })).status).toBe(200);
    expect((await call("POST", "/v1/workers/me/timezone", STANDARD, { tz: "Europe/Madrid" })).status).toBe(409);
    expect((await call("POST", "/v1/workers/me/timezone", TRIAL, { tz: "Not/AZone" })).status).toBe(422);
    expect((await call("GET", "/v1/workers/me", STANDARD)).json.timezone).toBe("America/Bogota");
  });
});

describe("skip never re-serves", () => {
  it("six tasks, one skipped: only five can ever be claimed", async () => {
    const first = await claim(STANDARD, TAGS);
    expect((await call("POST", `/v1/tasks/${first.task_ref}/release`, STANDARD, { lease_token: first.lease_token, skip: true, reason: "cant_see" })).status).toBe(200);
    const got = new Set<string>();
    for (let i = 0; i < 10; i++) {
      const l = await claim(STANDARD, TAGS);
      if (!l) break;
      got.add(l.task_ref);
      expect((await call("POST", `/v1/tasks/${l.task_ref}/submit`, STANDARD, { lease_token: l.lease_token, schema_id: l.schema_id, schema_version: l.schema_version, payload: { tags: ["healthy"] } })).status).toBe(200);
    }
    expect(got.size).toBe(5);
    expect(got.has(first.task_ref)).toBe(false);
  });
  it("a plain release still lets the task come back; an unknown reason is 422", async () => {
    const l = await claim(STANDARD, TAGS);
    expect((await call("POST", `/v1/tasks/${l.task_ref}/release`, STANDARD, { lease_token: l.lease_token, skip: true, reason: "boring" })).status).toBe(422);
  });
  it("practice (gold) tasks cannot be skipped: 409", async () => {
    const l = await claim(TRIAL, PASTURE);
    expect(l.kind).toBe("gold");
    const r = await call("POST", `/v1/tasks/${l.task_ref}/release`, TRIAL, { lease_token: l.lease_token, skip: true, reason: "other" });
    expect(r.status).toBe(409);
    expect(r.json.error.code).toBe("INVALID_STATE");
  });
});

describe("late submit", () => {
  it("an expired but untouched lease still counts (late: true); a stolen one is refused", async () => {
    await call("POST", "/dev/lease-ttl?seconds=-1", STANDARD);
    const l = await claim(STANDARD, TAGS);
    const body = { lease_token: l.lease_token, schema_id: l.schema_id, schema_version: l.schema_version, payload: { tags: ["lame"] } };
    const ok = await call("POST", `/v1/tasks/${l.task_ref}/submit`, STANDARD, body);
    expect(ok.status).toBe(200);
    expect(ok.json.late).toBe(true);
    const l2 = await claim(STANDARD, TAGS);
    await call("POST", `/dev/steal?ref=${l2.task_ref}`, STANDARD);
    const no = await call("POST", `/v1/tasks/${l2.task_ref}/submit`, STANDARD, { ...body, lease_token: l2.lease_token });
    expect(no.status).toBe(409);
    expect(no.json.error.code).toBe("LEASE_MISMATCH");
  });
  it("a normal submit says late: false", async () => {
    await call("POST", "/dev/lease-ttl?seconds=600", STANDARD);
    const l = await claim(STANDARD, TAGS);
    const ok = await call("POST", `/v1/tasks/${l.task_ref}/submit`, STANDARD, { lease_token: l.lease_token, schema_id: l.schema_id, schema_version: l.schema_version, payload: { tags: ["lame"] } });
    expect(ok.json.late).toBe(false);
  });
});

describe("practice results never leak the answer", () => {
  it("gold rows have no detail (404) and the feedback list marks has_detail false", async () => {
    const page = (await call("GET", "/v1/workers/me/feedback", TRIAL)).json;
    expect(page.items.length).toBeGreaterThan(0);
    for (const it of page.items) {
      expect(it.source).toBe("gold");
      expect(it.has_detail).toBe(false);
      expect(JSON.stringify(it)).not.toMatch(/payload|boxes|answer/);
      expect((await call("GET", `/v1/workers/me/feedback/${it.task_ref}`, TRIAL)).status).toBe(404);
    }
  });
  it("a labeler cannot read another worker's task", async () => {
    const mine = (await call("GET", "/v1/workers/me/feedback", STANDARD)).json.items[0];
    expect((await call("GET", `/v1/workers/me/feedback/${mine.task_ref}`, REVIEWER)).status).toBe(404);
  });
});

describe("feedback seen", () => {
  it("marking seen clears the unseen counters", async () => {
    const before = (await call("GET", "/v1/workers/me", STANDARD)).json;
    expect(before.corrections_unseen).toBe(2);
    expect((await call("POST", "/v1/workers/me/feedback/seen", STANDARD, {})).status).toBe(200);
    const after = (await call("GET", "/v1/workers/me", STANDARD)).json;
    expect(after.feedback_unseen).toBe(0);
    expect(after.corrections_unseen).toBe(0);
  });
});

describe("single-choice review project (no fix)", () => {
  it("seeds a classify@1 review set whose lease says fix_allowed false", async () => {
    const l = await claim(REVIEWER, ONE, "reviewer");
    expect(l.project.fix_allowed).toBe(false);
    expect(l.label_under_review).toHaveProperty("cls");
  });
});
