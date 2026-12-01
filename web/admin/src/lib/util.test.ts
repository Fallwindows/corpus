import { describe, expect, it } from "vitest";
import { compareValues, countBy, formatAge, oldestFirst, sortRows } from "./util";
import type { DisputeView } from "./api";

describe("util", () => {
  it("formats ages", () => {
    const now = Date.parse("2026-01-02T00:00:00Z");
    expect(formatAge("2026-01-01T23:59:30Z", now)).toBe("30s");
    expect(formatAge("2026-01-01T23:15:00Z", now)).toBe("45m");
    expect(formatAge("2026-01-01T18:48:00Z", now)).toBe("5h 12m");
    expect(formatAge("2025-12-29T20:00:00Z", now)).toBe("3d 4h");
  });
  it("sorts with nulls last and numeric-aware strings", () => {
    expect(compareValues(null, 1)).toBeGreaterThan(0);
    expect(compareValues("shard-2", "shard-10")).toBeLessThan(0);
    expect(sortRows([3, 1, 2], (x) => x, "desc")).toEqual([3, 2, 1]);
  });
  it("orders disputes oldest first and counts by kind", () => {
    const mk = (ref: string, at: string, kind: DisputeView["kind"]): DisputeView => ({
      dispute_ref: ref, task_ref: "t", kind, asset_id: "a", labeler_id: null, created_at: at, state: "open",
    });
    const rows = [mk("b", "2026-01-02T00:00:00Z", "gold_failed"), mk("a", "2026-01-01T00:00:00Z", "gold_failed")];
    expect(oldestFirst(rows).map((r) => r.dispute_ref)).toEqual(["a", "b"]);
    expect(countBy(rows, (r) => r.kind)).toEqual({ gold_failed: 2 });
  });
});
