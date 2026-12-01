/**
 * Pure geometry for the bbox task UI. All coordinates are SOURCE-IMAGE pixels, origin top-left —
 * exactly the bbox@1 payload contract (corpus/core/tasks/schemas.py, comparer bbox_iou):
 *   {"boxes": [{"x": 10, "y": 20, "w": 30.5, "h": 40, "cls": "cow"}]}  x,y >= 0, w,h > 0, no extra keys.
 */

export interface Box { id: string; x: number; y: number; w: number; h: number; cls: string }
export interface Pt { x: number; y: number }
export type Handle = "nw" | "ne" | "sw" | "se";

export interface BboxPayload { boxes: { x: number; y: number; w: number; h: number; cls: string }[] }

/** Boxes smaller than this (source px) on either side are treated as an accidental tap. */
export const MIN_SIDE = 4;

const r1 = (v: number) => Math.round(v * 10) / 10;

export function clamp(v: number, lo: number, hi: number) {
  return Math.min(hi, Math.max(lo, v));
}

/** Rectangle spanned by two points, clamped to the image. */
export function rectFrom(a: Pt, b: Pt, W: number, H: number) {
  const x0 = clamp(Math.min(a.x, b.x), 0, W), x1 = clamp(Math.max(a.x, b.x), 0, W);
  const y0 = clamp(Math.min(a.y, b.y), 0, H), y1 = clamp(Math.max(a.y, b.y), 0, H);
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
}

export function isTooSmall(r: { w: number; h: number }) {
  return r.w < MIN_SIDE || r.h < MIN_SIDE;
}

export function moveBox(b: Box, dx: number, dy: number, W: number, H: number): Box {
  return { ...b, x: clamp(b.x + dx, 0, Math.max(0, W - b.w)), y: clamp(b.y + dy, 0, Math.max(0, H - b.h)) };
}

/** Drag one corner to point p; the opposite corner stays fixed. */
export function resizeBox(b: Box, handle: Handle, p: Pt, W: number, H: number): Box {
  const fixed: Pt = {
    x: handle === "nw" || handle === "sw" ? b.x + b.w : b.x,
    y: handle === "nw" || handle === "ne" ? b.y + b.h : b.y,
  };
  const r = rectFrom(fixed, p, W, H);
  return { ...b, ...r, w: Math.max(r.w, MIN_SIDE), h: Math.max(r.h, MIN_SIDE) };
}

/** Topmost (last drawn) box containing p, preferring the smallest when nested. */
export function hitTest(boxes: Box[], p: Pt, pad = 0): Box | undefined {
  const hits = boxes.filter((b) => p.x >= b.x - pad && p.x <= b.x + b.w + pad && p.y >= b.y - pad && p.y <= b.y + b.h + pad);
  if (!hits.length) return undefined;
  return hits.reduce((best, b) => (b.w * b.h < best.w * best.h ? b : best));
}

export function corners(b: Box): Record<Handle, Pt> {
  return {
    nw: { x: b.x, y: b.y }, ne: { x: b.x + b.w, y: b.y },
    sw: { x: b.x, y: b.y + b.h }, se: { x: b.x + b.w, y: b.y + b.h },
  };
}

/** Draft → contract payload: strip client ids, round to 0.1 px, clamp to the image, drop invalid. */
export function toPayload(boxes: Box[], W: number, H: number): BboxPayload {
  const out: BboxPayload["boxes"] = [];
  for (const b of boxes) {
    const x = r1(clamp(b.x, 0, W)), y = r1(clamp(b.y, 0, H));
    const w = r1(Math.min(b.w, W - x)), h = r1(Math.min(b.h, H - y));
    if (!(w > 0 && h > 0) || !b.cls) continue;
    out.push({ x, y, w, h, cls: b.cls });
  }
  return { boxes: out };
}

/** Contract payload (e.g. label_under_review) → draft boxes. Tolerates a JSON string. */
export function fromPayload(p: unknown): Box[] | null {
  let v = p;
  if (typeof v === "string") { try { v = JSON.parse(v); } catch { return null; } }
  if (!v || typeof v !== "object" || !Array.isArray((v as BboxPayload).boxes)) return null;
  return (v as BboxPayload).boxes
    .filter((b) => b && [b.x, b.y, b.w, b.h].every((n) => typeof n === "number" && Number.isFinite(n)))
    .map((b, i) => ({ id: `r${i}`, x: b.x, y: b.y, w: b.w, h: b.h, cls: String(b.cls ?? "") }));
}
