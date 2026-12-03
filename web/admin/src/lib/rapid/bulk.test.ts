import { describe, expect, it } from "vitest";
import { ApiError } from "../api";
import { BULK_MAX, bulkChoices, canConfirm, counted, countMismatch, dryRunBody, runBody, validClassPair, validLabeler } from "./bulk";
import type { BulkResult, DecisionCardData } from "./types";

const card = (ref: string, audit = false) => ({ card_ref: ref, audit }) as DecisionCardData;
const form = { kind: "review_reject" as const, labeler: "", classPair: "", choice: "uphold" as const };
const res = (o: Partial<BulkResult>): BulkResult => ({ count: 0, resolved: 0, replayed: 0, failed: 0, items: [], dry_run: true, ...o });

describe("bulk dry run", () => {
  it("asks with the choice and the filter, with no note or count", () => {
    expect(dryRunBody(form)).toEqual({ filter: { kind: "review_reject" }, choice: "uphold", dry_run: true });
    expect(dryRunBody({ ...form, kind: "disagreement", classPair: " Calf:Cow ", choice: "both_fine", labeler: "" }).filter).toEqual({ kind: "disagreement", class_pair: "calf:cow" });
  });
  it("sends the labeler and the class pair in the filter of a real run too", () => {
    const id = "00000000-0000-4000-8000-000000000001";
    expect(runBody({ ...form, labeler: ` ${id} `, classPair: "calf:cow" }, "  because  ", 4)).toEqual({
      filter: { kind: "review_reject", labeler_id: id, class_pair: "calf:cow" }, choice: "uphold", note: "because", expected_count: 4,
    });
  });
  it("validates the optional fields", () => {
    expect(validClassPair("")).toBe(true);
    expect(validClassPair("calf:cow")).toBe(true);
    expect(validClassPair("calf")).toBe(false);
    expect(validLabeler("nope")).toBe(false);
    expect(validLabeler("00000000-0000-4000-8000-000000000001")).toBe(true);
  });
  it("takes the count and the first 6 pictures from the dry run, skipping audit cards", () => {
    const preview = [card("a"), card("b", true), ...Array.from({ length: 6 }, (_, i) => card(`c${i}`))];
    const c = counted(res({ count: 37, preview }));
    expect(c).toMatchObject({ count: 37, capped: false });
    expect(c.thumbs).toHaveLength(6);
    expect(c.thumbs.some((x) => x.audit)).toBe(false);
  });
  it("marks a group over the cap", () => {
    expect(counted(res({ count: 201, capped: true })).capped).toBe(true);
    expect(counted(res({ count: BULK_MAX + 1 })).capped).toBe(true);
    expect(counted(res({ count: BULK_MAX })).capped).toBe(false);
  });
  it("offers only both_fine and both_wrong for a pair disagreement", () => {
    expect(bulkChoices("disagreement").map((c) => c.id).sort()).toEqual(["both_fine", "both_wrong"]);
  });
});

describe("confirming", () => {
  const ok = { counted: { count: 4, capped: false, thumbs: [] }, stale: false, note: "reason", typed: "4", busy: false };
  it("needs an exact count, a note and the count typed back", () => {
    expect(canConfirm(ok)).toBe(true);
    expect(canConfirm({ ...ok, typed: "3" })).toBe(false);
    expect(canConfirm({ ...ok, note: "  " })).toBe(false);
    expect(canConfirm({ ...ok, busy: true })).toBe(false);
    expect(canConfirm({ ...ok, counted: null })).toBe(false);
  });
  it("refuses a capped group, an empty group and a stale count", () => {
    expect(canConfirm({ ...ok, counted: { count: 201, capped: true, thumbs: [] }, typed: "201" })).toBe(false);
    expect(canConfirm({ ...ok, counted: { count: 0, capped: false, thumbs: [] }, typed: "0" })).toBe(false);
    expect(canConfirm({ ...ok, stale: true })).toBe(false);
  });
  it("reads the server's new count from a 409, and ignores other errors", () => {
    expect(countMismatch(new ApiError(409, "INVALID_STATE", "bulk count is 3, expected 4"))).toEqual({ now: 3 });
    expect(countMismatch(new ApiError(409, "INVALID_STATE", "something else"))).toEqual({ now: null });
    expect(countMismatch(new ApiError(409, "IDEMPOTENCY_CONFLICT", "x"))).toBeNull();
    expect(countMismatch(new ApiError(503, "UNAVAILABLE", "x"))).toBeNull();
  });
});
