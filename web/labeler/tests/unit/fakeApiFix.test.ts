import { beforeEach, describe, expect, it } from "vitest";
import { handleDemoRequest } from "@/lib/demo/fakeApi";

const REVIEWER = "33333333-3333-4333-8333-333333333333";
const PASTURE = "00000000-0000-4000-8000-000000000001";
const TAGS = "00000000-0000-4000-8000-000000000002";

async function call(path: string, body: unknown, key?: string) {
  const res = await handleDemoRequest(new Request(`http://demo/api${path}`, {
    method: "POST", body: JSON.stringify(body),
    headers: { "X-Worker-Id": REVIEWER, "Content-Type": "application/json", ...(key ? { "Idempotency-Key": key } : {}) },
  }));
  const text = await res.text();
  return { status: res.status, json: text ? JSON.parse(text) : null };
}

async function claimReview(project: string) {
  const r = await call("/v1/tasks/claim", { project_id: project, role: "reviewer" });
  expect(r.status).toBe(200);
  return r.json;
}

beforeEach(async () => { await call("/dev/reset", {}); });

describe("demo review fix (decisions.md #52)", () => {
  it("preview-fix and decide(fix) agree on a bbox label", async () => {
    const l = await claimReview(PASTURE);
    expect(l.asset.work_url).toBe(l.asset.media_url);
    const boxes = l.label_under_review.boxes as { x: number; y: number; w: number; h: number; cls: string }[];
    const minor = { boxes: [{ ...boxes[0], w: boxes[0].w * 0.95 }, boxes[1]] };
    const major = { boxes: [{ ...boxes[0], cls: "calf" }, boxes[1]] };
    const p1 = await call(`/v1/reviews/${l.task_ref}/preview-fix`, { lease_token: l.lease_token, corrected_payload: minor });
    const p2 = await call(`/v1/reviews/${l.task_ref}/preview-fix`, { lease_token: l.lease_token, corrected_payload: major });
    expect([p1.json.severity, p2.json.severity]).toEqual(["minor", "major"]);
    expect((await call(`/v1/reviews/${l.task_ref}/preview-fix`,
                       { lease_token: l.lease_token + 1, corrected_payload: minor })).status).toBe(409);
    expect((await call(`/v1/reviews/${l.task_ref}/decide`, { lease_token: l.lease_token, decision: "fix" }, "k0")).status).toBe(422);
    const d = await call(`/v1/reviews/${l.task_ref}/decide`,
                         { lease_token: l.lease_token, decision: "fix", corrected_payload: major }, "k1");
    expect(d.json).toMatchObject({ severity: "major", reviewed_task_state: "disputed" });
    expect(d.json.correction_id).toBeTruthy();
  });

  it("classify@2 is minor at jaccard 0.8", async () => {
    const l = await claimReview(TAGS);
    const tags = l.label_under_review.tags as string[];
    const p = await call(`/v1/reviews/${l.task_ref}/preview-fix`,
                         { lease_token: l.lease_token, corrected_payload: { tags: [...tags, "injured", "thin", "lame", "healthy"].filter((t, i, a) => a.indexOf(t) === i) } });
    expect(p.status).toBe(200);
    const same = await call(`/v1/reviews/${l.task_ref}/preview-fix`,
                            { lease_token: l.lease_token, corrected_payload: { tags } });
    expect(same.json).toEqual({ severity: "minor", score: 1 });
    const bad = await call(`/v1/reviews/${l.task_ref}/preview-fix`,
                           { lease_token: l.lease_token, corrected_payload: { tags: ["horse"] } });
    expect(bad.status).toBe(422);
  });
});
