"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { clampView, FIT, panBy, pinch, wheelFactor, zoomAt, type Pt, type View } from "@/lib/zoom";

interface PointerLike { pointerId: number; clientX: number; clientY: number; pointerType?: string }

/** Zoom/pan state of one media frame, plus the gesture plumbing the layers on top of it share. */
export interface ZoomCtl {
  view: View;
  zoomed: boolean;
  fit: () => void;
  /** zoom by a factor around a client point (default: frame centre) */
  zoomBy: (factor: number, client?: Pt) => void;
  /** pan by client px */
  pan: (dx: number, dy: number) => void;
  /**
   * Multi-touch: feed every pointer event here first. Returns true when the event belongs to a
   * two-finger pinch (or to a finger that took part in one): the caller must then cancel its own
   * gesture (e.g. a box being drawn) and ignore the event.
   */
  pointerDown: (e: PointerLike) => boolean;
  pointerMove: (e: PointerLike) => boolean;
  pointerUp: (e: PointerLike) => boolean;
  /** Call on a tap (pointer up without a drag). Returns true if it completed a double tap (zoom toggled). */
  tap: (e: PointerLike) => boolean;
}

const DOUBLE_TAP_MS = 320;
const DOUBLE_TAP_PX = 40;

export function useZoom(frameRef: RefObject<HTMLElement | null>, enabled = true): ZoomCtl {
  const [view, setViewState] = useState<View>(FIT);
  const viewRef = useRef(view);
  const setView = useCallback((v: View) => { viewRef.current = v; setViewState(v); }, []);

  const size = () => {
    const el = frameRef.current;
    return el ? { w: el.clientWidth, h: el.clientHeight, r: el.getBoundingClientRect() } : null;
  };
  const local = (p: Pt, r: DOMRect): Pt => ({ x: p.x - r.left, y: p.y - r.top });

  const fit = useCallback(() => setView(FIT), [setView]);
  const zoomBy = useCallback((factor: number, client?: Pt) => {
    const s = size();
    if (!s) return;
    const c = client ? local(client, s.r) : { x: s.w / 2, y: s.h / 2 };
    setView(zoomAt(viewRef.current, factor, c, s.w, s.h));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [setView]);
  const pan = useCallback((dx: number, dy: number) => {
    const s = size();
    if (s) setView(panBy(viewRef.current, dx, dy, s.w, s.h));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [setView]);

  // Re-clamp when the frame is resized (rotation, window resize).
  useEffect(() => {
    const el = frameRef.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setView(clampView(viewRef.current, el.clientWidth, el.clientHeight)));
    ro.observe(el);
    return () => ro.disconnect();
  }, [frameRef, setView]);

  // Wheel: ctrl/cmd + wheel (and trackpad pinch, which arrives as ctrl+wheel) zooms at the cursor;
  // a plain wheel pans while zoomed and scrolls the page otherwise. Non-passive so we can stop the
  // page from zooming/scrolling.
  useEffect(() => {
    const el = frameRef.current;
    if (!el || !enabled) return;
    const onWheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        const r = el.getBoundingClientRect();
        setView(zoomAt(viewRef.current, wheelFactor(e.deltaY, e.deltaMode), { x: e.clientX - r.left, y: e.clientY - r.top }, el.clientWidth, el.clientHeight));
      } else if (viewRef.current.z > 1.001) {
        e.preventDefault();
        setView(panBy(viewRef.current, -e.deltaX, -e.deltaY, el.clientWidth, el.clientHeight));
      }
    };
    el.addEventListener("wheel", onWheel, { passive: false });
    return () => el.removeEventListener("wheel", onWheel);
  }, [frameRef, enabled, setView]);

  const pts = useRef(new Map<number, Pt>());
  const pinchRef = useRef<{ ids: [number, number]; start: View; a0: Pt; b0: Pt } | null>(null);
  const swallowed = useRef(new Set<number>());
  const lastTap = useRef<{ t: number; x: number; y: number } | null>(null);

  const pointerDown = useCallback((e: PointerLike) => {
    if (e.pointerType === "mouse") return false; // a mouse is one pointer: never part of a pinch
    pts.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (!enabled || pts.current.size < 2) return false;
    const [ia, ib] = [...pts.current.keys()].slice(-2);
    const s = size();
    if (!s) return false;
    pinchRef.current = {
      ids: [ia, ib], start: viewRef.current,
      a0: local(pts.current.get(ia)!, s.r), b0: local(pts.current.get(ib)!, s.r),
    };
    swallowed.current.add(ia); swallowed.current.add(ib);
    lastTap.current = null;
    return true;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled]);

  const pointerMove = useCallback((e: PointerLike) => {
    if (pts.current.has(e.pointerId)) pts.current.set(e.pointerId, { x: e.clientX, y: e.clientY });
    const p = pinchRef.current;
    if (p && p.ids.includes(e.pointerId)) {
      const s = size();
      const a = pts.current.get(p.ids[0]), b = pts.current.get(p.ids[1]);
      if (s && a && b) setView(pinch(p.start, p.a0, p.b0, local(a, s.r), local(b, s.r), s.w, s.h));
      return true;
    }
    return swallowed.current.has(e.pointerId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [setView]);

  const pointerUp = useCallback((e: PointerLike) => {
    pts.current.delete(e.pointerId);
    if (pinchRef.current?.ids.includes(e.pointerId)) pinchRef.current = null;
    const was = swallowed.current.delete(e.pointerId);
    return was;
  }, []);

  const tap = useCallback((e: PointerLike) => {
    if (!enabled) return false;
    const now = performance.now();
    const prev = lastTap.current;
    if (prev && now - prev.t < DOUBLE_TAP_MS && Math.hypot(e.clientX - prev.x, e.clientY - prev.y) < DOUBLE_TAP_PX) {
      lastTap.current = null;
      if (viewRef.current.z > 1.001) setView(FIT);
      else zoomBy(2.5, { x: e.clientX, y: e.clientY });
      return true;
    }
    lastTap.current = { t: now, x: e.clientX, y: e.clientY };
    return false;
  }, [enabled, setView, zoomBy]);

  return useMemo(() => ({
    view, zoomed: view.z > 1.001, fit, zoomBy, pan, pointerDown, pointerMove, pointerUp, tap,
  }), [view, fit, zoomBy, pan, pointerDown, pointerMove, pointerUp, tap]);
}
