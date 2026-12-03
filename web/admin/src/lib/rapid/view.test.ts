import { describe, expect, it } from "vitest";
import { disagreeingBoxes, focusRegion, medianSeconds, ordinalEn, parseReason, sidesOf, viewFor, visibleRect } from "./view";
import type { DecisionCardData } from "./types";

function card(over: Partial<DecisionCardData> = {}): DecisionCardData {
  return {
    card_ref: "c", card_type: "disagreement", state: "open",
    project: { project_id: "p", name: "P", schema_id: "bbox", schema_version: 1, classes: [], instructions_md: "", multi_label: false, comparer: "bbox_iou" },
    created_at: "", dispute_refs: ["a", "b"],
    asset: { asset_id: "x", media_type: "image", width: 1000, height: 800, image_url: "u" },
    labels: [
      { slot: "A", schema_id: "bbox", schema_version: 1, payload: { boxes: [{ x: 100, y: 100, w: 80, h: 80, cls: "cow" }, { x: 600, y: 500, w: 100, h: 100, cls: "cow" }] } },
      { slot: "B", schema_id: "bbox", schema_version: 1, payload: { boxes: [{ x: 102, y: 101, w: 80, h: 80, cls: "cow" }, { x: 620, y: 520, w: 100, h: 100, cls: "calf" }] } },
    ],
    comparison: { between: ["A", "B"], detail: {
      comparer: "bbox_iou", version: 2, kind: "boxes", score: 0.5, agreed: false, threshold: 0.9, threshold_name: "iou_min",
      matched: [{ a: 0, b: 0, score: 0.95, ok: true }], class_mismatches: [{ a: 1, b: 1, a_cls: "cow", b_cls: "calf", score: 0.9 }],
      unmatched_a: [], unmatched_b: [], tags: null } },
    score: 0.5, review: null, suggestion: null, choices: [], class_pairs: [], audit: false, resolution: null, ...over,
  };
}

describe("sides and disagreements", () => {
  it("orders sides by the comparison: a gold fail draws gold first", () => {
    const c = card({
      card_type: "gold_fail",
      labels: [
        { slot: "answer", schema_id: "bbox", schema_version: 1, payload: { boxes: [] } },
        { slot: "gold", schema_id: "bbox", schema_version: 1, payload: { boxes: [] } },
      ],
      comparison: { ...card().comparison!, between: ["gold", "answer"] },
    });
    const s = sidesOf(c);
    expect(s.first?.slot).toBe("gold");
    expect(s.second?.slot).toBe("answer");
  });
  it("flags class mismatches, unmatched boxes and below-threshold pairs, not clean matches", () => {
    const d = disagreeingBoxes(card());
    expect([...d.first]).toEqual([1]);
    expect([...d.second]).toEqual([1]);
    const c = card();
    c.comparison!.detail.matched = [{ a: 0, b: 0, score: 0.7, ok: false }];
    c.comparison!.detail.unmatched_b = [3];
    const e = disagreeingBoxes(c);
    expect([...e.first].sort()).toEqual([0, 1]);
    expect([...e.second].sort()).toEqual([0, 1, 3]);
  });
});

describe("focus region and view maths", () => {
  it("zooms to the disagreeing area only", () => {
    const r = focusRegion(card());
    expect(r.x).toBeGreaterThan(400);
    expect(r.w).toBeLessThan(500);
  });
  it("falls back to the whole image with no boxes", () => {
    expect(focusRegion(card({ labels: [], comparison: null }))).toEqual({ x: 0, y: 0, w: 1000, h: 800 });
  });
  it("the visible rect of the view contains the region", () => {
    const r = focusRegion(card());
    const vis = visibleRect(viewFor(r, 1200, 700), 1200, 700);
    expect(vis.x).toBeLessThanOrEqual(r.x + 1e-6);
    expect(vis.x + vis.w).toBeGreaterThanOrEqual(r.x + r.w - 1e-6);
    expect(vis.y + vis.h).toBeGreaterThanOrEqual(r.y + r.h - 1e-6);
  });
});

describe("small formatters", () => {
  it("parses the reviewer's reason: chips then note", () => {
    expect(parseReason("wrong_class, extra_box: left one is a calf")).toEqual({ chips: ["wrong_class", "extra_box"], note: "left one is a calf" });
    expect(parseReason("box_too_loose")).toEqual({ chips: ["box_too_loose"], note: null });
    expect(parseReason("It is just a sentence, really")).toEqual({ chips: [], note: "It is just a sentence, really" });
    expect(parseReason(null)).toEqual({ chips: [], note: null });
  });
  it("ordinals", () => {
    expect([1, 2, 3, 4, 11, 12, 13, 21, 22].map(ordinalEn)).toEqual(["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd"]);
  });
  it("median seconds", () => {
    expect(medianSeconds([])).toBeNull();
    expect(medianSeconds([1000, 3000, 2000])).toBe(2);
    expect(medianSeconds([1000, 2000])).toBe(1.5);
  });
});
