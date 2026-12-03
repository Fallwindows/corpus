// Turns a contract DecisionCard into what the screen draws: two sides (solid / dashed), which boxes disagree,
// the region to zoom to, and small formatters. Pure, unit-tested.
import type { Box, CardLabel, DecisionCardData, LabelPayload, Slot } from "./types";

export interface Rect { x: number; y: number; w: number; h: number }

export interface Sides {
  /** drawn solid. Comparison side A (for a gold fail this is the gold answer), or the only label. */
  first: CardLabel | null;
  /** drawn dashed */
  second: CardLabel | null;
}

export function sidesOf(card: DecisionCardData): Sides {
  const find = (slot: Slot) => card.labels.find((l) => l.slot === slot) ?? null;
  if (card.comparison) return { first: find(card.comparison.between[0]), second: find(card.comparison.between[1]) };
  return { first: card.labels[0] ?? null, second: card.labels[1] ?? null };
}

export const boxesOf = (l: CardLabel | null | undefined): Box[] => l?.payload.boxes ?? [];

/** Boxes taking part in a disagreement, per side: unmatched, class mismatch, or a matched pair below the threshold. */
export function disagreeingBoxes(card: DecisionCardData): { first: Set<number>; second: Set<number> } {
  const first = new Set<number>();
  const second = new Set<number>();
  const d = card.comparison?.detail;
  if (!d || d.kind !== "boxes") return { first, second };
  d.unmatched_a.forEach((i) => first.add(i));
  d.unmatched_b.forEach((i) => second.add(i));
  d.class_mismatches.forEach((m) => { first.add(m.a); second.add(m.b); });
  d.matched.forEach((m) => { if (!m.ok) { first.add(m.a); second.add(m.b); } });
  return { first, second };
}

export function union(rs: Rect[]): Rect | null {
  if (!rs.length) return null;
  const x0 = Math.min(...rs.map((r) => r.x));
  const y0 = Math.min(...rs.map((r) => r.y));
  const x1 = Math.max(...rs.map((r) => r.x + r.w));
  const y1 = Math.max(...rs.map((r) => r.y + r.h));
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
}

export function imageSize(card: DecisionCardData): { w: number; h: number } {
  return { w: card.asset.width ?? 1280, h: card.asset.height ?? 960 };
}

/** The region to zoom to on open: disagreeing boxes, else every box, else the whole image. Padded and clamped. */
export function focusRegion(card: DecisionCardData): Rect {
  const { w: W, h: H } = imageSize(card);
  const whole: Rect = { x: 0, y: 0, w: W, h: H };
  const { first, second } = sidesOf(card);
  const fb = boxesOf(first);
  const sb = boxesOf(second);
  const d = disagreeingBoxes(card);
  const picked: Box[] = [...fb.filter((_, i) => d.first.has(i)), ...sb.filter((_, i) => d.second.has(i))];
  const base = union(picked.length ? picked : [...fb, ...sb]);
  if (!base) return whole;
  const padX = Math.max(base.w * 0.18, W * 0.04);
  const padY = Math.max(base.h * 0.18, H * 0.04);
  let r: Rect = { x: base.x - padX, y: base.y - padY, w: base.w + 2 * padX, h: base.h + 2 * padY };
  const minW = W * 0.3;
  const minH = H * 0.3;
  if (r.w < minW) r = { ...r, x: r.x - (minW - r.w) / 2, w: minW };
  if (r.h < minH) r = { ...r, y: r.y - (minH - r.h) / 2, h: minH };
  const x0 = Math.max(0, r.x);
  const y0 = Math.max(0, r.y);
  const x1 = Math.min(W, r.x + r.w);
  const y1 = Math.min(H, r.y + r.h);
  r = { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  return r.w * r.h > 0.8 * W * H ? whole : r; // no point zooming when it is nearly the whole picture
}

export interface View { cx: number; cy: number; scale: number }

/** The view (centre + screen pixels per image pixel) that shows `r` inside a container of cw x ch. */
export function viewFor(r: Rect, cw: number, ch: number): View {
  const scale = Math.min(cw / r.w, ch / r.h);
  return { cx: r.x + r.w / 2, cy: r.y + r.h / 2, scale: Number.isFinite(scale) && scale > 0 ? scale : 1 };
}

/** The image rectangle visible in the container for a view. */
export function visibleRect(v: View, cw: number, ch: number): Rect {
  const w = cw / v.scale;
  const h = ch / v.scale;
  return { x: v.cx - w / 2, y: v.cy - h / 2, w, h };
}

/** Splits the reviewer's reason string: leading chips, then ": note". */
export function parseReason(reason: string | null): { chips: string[]; note: string | null } {
  if (!reason) return { chips: [], note: null };
  const i = reason.indexOf(": ");
  const head = i >= 0 ? reason.slice(0, i) : reason;
  const note = i >= 0 ? reason.slice(i + 2) : null;
  const chips = head.split(",").map((s) => s.trim()).filter((s) => /^[a-z][a-z0-9_]*$/.test(s));
  // a plain sentence without chips is all note
  return chips.length && chips.length === head.split(",").length ? { chips, note } : { chips: [], note: reason };
}

/** "1st", "2nd", "3rd", "4th" (English); callers pick the Spanish form. */
export function ordinalEn(n: number): string {
  const v = n % 100;
  if (v >= 11 && v <= 13) return `${n}th`;
  return `${n}${["th", "st", "nd", "rd"][n % 10 > 3 ? 0 : n % 10]}`;
}

export const hasBoxes = (p: LabelPayload | undefined): boolean => !!p?.boxes;

/** Median of milliseconds, in seconds with one decimal; null with no data. */
export function medianSeconds(ms: number[]): number | null {
  if (!ms.length) return null;
  const s = [...ms].sort((a, b) => a - b);
  const m = s.length % 2 ? s[(s.length - 1) / 2] : (s[s.length / 2 - 1] + s[s.length / 2]) / 2;
  return Math.round(m / 100) / 10;
}
