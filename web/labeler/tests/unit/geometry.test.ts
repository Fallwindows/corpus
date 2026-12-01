import { describe, expect, it } from "vitest";
import { fromPayload, hitTest, isTooSmall, moveBox, rectFrom, resizeBox, toPayload, type Box } from "@/tasks/bbox/geometry";
import { findTaskUI } from "@/tasks/registry";

const box = (o: Partial<Box> = {}): Box => ({ id: "a", x: 10, y: 20, w: 30, h: 40, cls: "cow", ...o });

describe("bbox geometry", () => {
  it("rectFrom normalises direction and clamps to the image", () => {
    expect(rectFrom({ x: 50, y: 60 }, { x: 10, y: 20 }, 100, 100)).toEqual({ x: 10, y: 20, w: 40, h: 40 });
    expect(rectFrom({ x: -5, y: -5 }, { x: 150, y: 50 }, 100, 80)).toEqual({ x: 0, y: 0, w: 100, h: 50 });
  });
  it("treats tiny drags as taps", () => {
    expect(isTooSmall({ w: 2, h: 50 })).toBe(true);
    expect(isTooSmall({ w: 10, h: 10 })).toBe(false);
  });
  it("moves within bounds and resizes from a corner", () => {
    expect(moveBox(box(), 100, -100, 100, 100)).toMatchObject({ x: 70, y: 0 });
    expect(resizeBox(box(), "se", { x: 60, y: 90 }, 100, 100)).toMatchObject({ x: 10, y: 20, w: 50, h: 70 });
    expect(resizeBox(box(), "nw", { x: 0, y: 0 }, 100, 100)).toMatchObject({ x: 0, y: 0, w: 40, h: 60 });
  });
  it("hit-tests the smallest containing box", () => {
    const big = box({ id: "big", x: 0, y: 0, w: 100, h: 100 });
    const small = box({ id: "small", x: 10, y: 10, w: 10, h: 10 });
    expect(hitTest([small, big], { x: 15, y: 15 })?.id).toBe("small");
    expect(hitTest([small, big], { x: 50, y: 50 })?.id).toBe("big");
    expect(hitTest([small], { x: 50, y: 50 })).toBeUndefined();
  });
});

describe("bbox@1 payload (contract: corpus/core/tasks/schemas.py)", () => {
  it("emits exactly {boxes:[{x,y,w,h,cls}]} with no client ids and valid numbers", () => {
    const p = toPayload([box({ x: 10.04, y: 20.06 }), box({ id: "z", w: 0 }), box({ id: "q", x: 790, w: 50 })], 800, 600);
    expect(p).toEqual({ boxes: [{ x: 10, y: 20.1, w: 30, h: 40, cls: "cow" }, { x: 790, y: 20, w: 10, h: 40, cls: "cow" }] });
    for (const b of p.boxes) {
      expect(Object.keys(b).sort()).toEqual(["cls", "h", "w", "x", "y"]);
      expect(b.x).toBeGreaterThanOrEqual(0);
      expect(b.w).toBeGreaterThan(0);
    }
  });
  it("parses label_under_review (object or JSON string), rejects garbage", () => {
    const lr = { boxes: [{ x: 1, y: 2, w: 3, h: 4, cls: "cow" }] };
    expect(fromPayload(lr)).toHaveLength(1);
    expect(fromPayload(JSON.stringify(lr))).toHaveLength(1);
    expect(fromPayload({ nope: 1 })).toBeNull();
    expect(fromPayload(null)).toBeNull();
  });
  it("registry resolves bbox@1 and nothing unknown", () => {
    expect(findTaskUI("bbox", 1)?.schemaId).toBe("bbox");
    expect(findTaskUI("bbox", 2)).toBeNull();
    expect(findTaskUI("segment", 1)).toBeNull();
  });
});
