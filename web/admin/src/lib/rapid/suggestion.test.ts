import { describe, expect, it } from "vitest";
import { enterChoice, suggestionFields, visibleSuggestion } from "./suggestion";
import type { DecisionCardData } from "./types";

function card(over: Partial<DecisionCardData> = {}): DecisionCardData {
  return {
    card_ref: "c1", card_type: "gold_fail", state: "open",
    project: { project_id: "p", name: "P", schema_id: "bbox", schema_version: 1, classes: [], instructions_md: "", multi_label: false, comparer: "bbox_iou" },
    created_at: "", dispute_refs: ["d1"], asset: { asset_id: "x", media_type: "image", width: 100, height: 100, image_url: "u" },
    labels: [], comparison: null, score: 0.87, review: null,
    suggestion: { choice: "pass_them", reason: "Near miss: 0.87 against 0.90" },
    choices: [], class_pairs: [], audit: false, resolution: null, ...over,
  };
}

describe("suggestion display", () => {
  it("shows the suggestion with its one-line reason; Enter accepts it", () => {
    const c = card();
    expect(visibleSuggestion(c)?.reason).toContain("Near miss");
    expect(enterChoice(c)).toBe("pass_them");
  });
  it("is hidden on an audited card even if one slipped through: nothing shown, Enter does nothing", () => {
    const c = card({ audit: true });
    expect(visibleSuggestion(c)).toBeNull();
    expect(enterChoice(c)).toBeNull();
    expect(suggestionFields(c, "pass_them")).toEqual({ shown: null, accepted: null });
  });
  it("is absent when the server sent none (how the server hides it on audited cards)", () => {
    expect(enterChoice(card({ suggestion: null }))).toBeNull();
  });
  it("ignores a suggestion that is not a choice of this card type", () => {
    expect(visibleSuggestion(card({ suggestion: { choice: "a_right", reason: "x" } }))).toBeNull();
  });
  it("records shown/accepted for the resolve body", () => {
    const c = card();
    expect(suggestionFields(c, "pass_them")).toEqual({ shown: "pass_them", accepted: true });
    expect(suggestionFields(c, "fail_stands")).toEqual({ shown: "pass_them", accepted: false });
  });
});
