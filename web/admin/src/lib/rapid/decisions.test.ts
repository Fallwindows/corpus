import { describe, expect, it } from "vitest";
import { DECISIONS, callsFor, choiceByKey, choicesFor, type CardType } from "./decisions";

const PAIR = ["d-a", "d-b"];
const ONE = ["d-1"];

describe("choice -> resolve calls (one row per choice)", () => {
  it("disagreement 1: A is right = approve A, reject B", () => {
    expect(callsFor("disagreement", "a_right", PAIR)).toEqual([
      { dispute_ref: "d-a", resolution: "approve" }, { dispute_ref: "d-b", resolution: "reject" }]);
  });
  it("disagreement 2: B is right = reject A, approve B", () => {
    expect(callsFor("disagreement", "b_right", PAIR)).toEqual([
      { dispute_ref: "d-a", resolution: "reject" }, { dispute_ref: "d-b", resolution: "approve" }]);
  });
  it("disagreement 3: both fine = approve both", () => {
    expect(callsFor("disagreement", "both_fine", PAIR)).toEqual([
      { dispute_ref: "d-a", resolution: "approve" }, { dispute_ref: "d-b", resolution: "approve" }]);
  });
  it("disagreement 4: both wrong = reject both, note required", () => {
    expect(callsFor("disagreement", "both_wrong", PAIR)).toEqual([
      { dispute_ref: "d-a", resolution: "reject" }, { dispute_ref: "d-b", resolution: "reject" }]);
    expect(choiceByKey("disagreement", "4")?.noteRequired).toBe(true);
  });
  it("review reject R: uphold the reviewer = reject the work", () => {
    expect(callsFor("review_reject", "uphold", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "reject" }]);
  });
  it("review reject A: overturn = approve the work", () => {
    expect(callsFor("review_reject", "overturn", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "approve" }]);
  });
  it("major fix C: use correction = accept_correction", () => {
    expect(callsFor("major_fix", "use_correction", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "accept_correction" }]);
  });
  it("major fix A: keep original = approve", () => {
    expect(callsFor("major_fix", "keep_original", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "approve" }]);
  });
  it("major fix R: both wrong = reject, note required", () => {
    expect(callsFor("major_fix", "both_wrong", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "reject" }]);
    expect(choiceByKey("major_fix", "r")?.noteRequired).toBe(true);
  });
  it("recheck fail R: uphold = reject", () => {
    expect(callsFor("recheck_fail", "uphold", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "reject" }]);
  });
  it("recheck fail A: overturn = approve", () => {
    expect(callsFor("recheck_fail", "overturn", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "approve" }]);
  });
  it("gold fail R: fail stands = reject", () => {
    expect(callsFor("gold_fail", "fail_stands", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "reject" }]);
  });
  it("gold fail A: pass them = approve", () => {
    expect(callsFor("gold_fail", "pass_them", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "approve" }]);
  });
  it("gold fail G: gold answer is wrong = approve + gold_wrong, note required", () => {
    expect(callsFor("gold_fail", "gold_wrong", ONE)).toEqual([{ dispute_ref: "d-1", resolution: "approve", gold_wrong: true }]);
    expect(choiceByKey("gold_fail", "G")?.noteRequired).toBe(true);
  });
});

describe("table shape", () => {
  it("has at most four choices per card, unique keys, notes only on 'both wrong' / 'gold wrong'", () => {
    for (const t of Object.keys(DECISIONS) as CardType[]) {
      const cs = choicesFor(t);
      expect(cs.length).toBeLessThanOrEqual(4);
      expect(new Set(cs.map((x) => x.key)).size).toBe(cs.length);
      for (const x of cs) expect(x.noteRequired).toBe(x.id === "both_wrong" || x.id === "gold_wrong");
    }
  });
  it("returns null for an unknown choice or a missing dispute", () => {
    expect(callsFor("review_reject", "nope", ONE)).toBeNull();
    expect(callsFor("disagreement", "a_right", ["only-one"])).toBeNull();
  });
});
