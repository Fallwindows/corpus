/**
 * Zoom/pan math for the media frame. A view is a CSS transform `translate(tx, ty) scale(z)` (origin
 * top-left) applied to a stage that exactly fills the frame at z = 1 ("fit"). Coordinates are
 * frame-relative CSS px. Labels never use these numbers: boxes are always mapped to original-image
 * pixels through the SVG's own coordinate system (getScreenCTM includes the transform).
 */
export interface View { z: number; tx: number; ty: number }
export interface Pt { x: number; y: number }

export const FIT: View = { z: 1, tx: 0, ty: 0 };
export const MAX_Z = 8;

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/** Keep the zoom within [1, MAX_Z] and the stage covering the whole frame (no empty edges). */
export function clampView(v: View, fw: number, fh: number): View {
  const z = clamp(Number.isFinite(v.z) ? v.z : 1, 1, MAX_Z);
  return { z, tx: clamp(v.tx, fw * (1 - z), 0), ty: clamp(v.ty, fh * (1 - z), 0) };
}

/** Zoom by `factor` keeping the stage point under frame point c fixed. */
export function zoomAt(v: View, factor: number, c: Pt, fw: number, fh: number): View {
  const z = clamp(v.z * factor, 1, MAX_Z);
  const qx = (c.x - v.tx) / v.z, qy = (c.y - v.ty) / v.z;
  return clampView({ z, tx: c.x - qx * z, ty: c.y - qy * z }, fw, fh);
}

export function panBy(v: View, dx: number, dy: number, fw: number, fh: number): View {
  return clampView({ z: v.z, tx: v.tx + dx, ty: v.ty + dy }, fw, fh);
}

/**
 * Two-finger pinch: `start` is the view when the second finger landed, a0/b0 the two fingers then,
 * a1/b1 now. The stage point under the start midpoint follows the current midpoint (pinch + pan).
 */
export function pinch(start: View, a0: Pt, b0: Pt, a1: Pt, b1: Pt, fw: number, fh: number): View {
  const d0 = Math.hypot(b0.x - a0.x, b0.y - a0.y), d1 = Math.hypot(b1.x - a1.x, b1.y - a1.y);
  const scale = d0 > 0 ? d1 / d0 : 1;
  const z = clamp(start.z * scale, 1, MAX_Z);
  const m0 = { x: (a0.x + b0.x) / 2, y: (a0.y + b0.y) / 2 };
  const m1 = { x: (a1.x + b1.x) / 2, y: (a1.y + b1.y) / 2 };
  const qx = (m0.x - start.tx) / start.z, qy = (m0.y - start.ty) / start.z;
  return clampView({ z, tx: m1.x - qx * z, ty: m1.y - qy * z }, fw, fh);
}

/** Wheel delta -> zoom factor (trackpad pinch arrives as ctrl+wheel with small deltas). */
export function wheelFactor(deltaY: number, deltaMode: number): number {
  const px = deltaMode === 1 ? deltaY * 16 : deltaMode === 2 ? deltaY * 400 : deltaY;
  return Math.exp(-clamp(px, -100, 100) / 200);
}

/**
 * Whether the original should replace the work rendition: the work image would be shown larger than
 * its own pixels ("zoomed past 100%"). shownWidthCss = frame width x zoom.
 */
export function needsOriginal(shownWidthCss: number, dpr: number, workNaturalWidth: number | null): boolean {
  if (!workNaturalWidth) return false;
  return shownWidthCss * Math.max(1, dpr) > workNaturalWidth * 1.05;
}
