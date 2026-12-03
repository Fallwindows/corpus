"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type PointerEvent as RPointerEvent } from "react";
import { useApp } from "@/components/AppProvider";
import { DockTools } from "@/components/Dock";
import { MediaView, type Dims, type ZoomCtl } from "@/components/MediaView";
import { inkOn, type ClassSet } from "@/lib/classes";
import type { DiffProps, EditorProps, ViewerProps } from "../types";
import { ClassChip } from "../shared/ClassChip";
import { useClasses } from "../shared/useClasses";
import { clamp, corners, fromPayload, hitTest, isTooSmall, moveBox, rectFrom, resizeBox, type Box, type Handle, type Pt } from "./geometry";
import s from "./Bbox.module.css";

export interface BboxDraft { boxes: Box[]; cls: string }

let seq = 0;
const newId = () => `b${Date.now().toString(36)}${(seq++).toString(36)}`;

type Gesture =
  | { mode: "draw"; start: Pt; cur: Pt; pointer: number }
  | { mode: "move"; id: string; start: Pt; orig: Box; moved: boolean; pointer: number }
  | { mode: "resize"; id: string; handle: Handle; orig: Box; pointer: number }
  | { mode: "pan"; x: number; y: number; pointer: number };

/**
 * Source-px per on-screen CSS px of the overlay at the current zoom, so handles, tags and hit pads
 * stay the same size on screen at any zoom. (clientWidth ignores the CSS transform, hence / z.)
 */
function useScale(ref: React.RefObject<SVGSVGElement | null>, W: number, z: number) {
  const [k0, setK0] = useState(1);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const update = () => setK0(el.clientWidth ? W / el.clientWidth : 1);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref, W]);
  return k0 / Math.max(1, z);
}

function BoxShapes({ boxes, k, selected, cs }: { boxes: Box[]; k: number; selected?: string | null; cs: ClassSet }) {
  return (
    <>
      {boxes.map((b, i) => {
        const c = cs.color(b.cls);
        const sel = b.id === selected;
        const fs = 13 * k;
        const tag = `${i + 1} ${cs.label(b.cls)}`;
        const ty = b.y - fs * 1.5 < 0 ? b.y + 2 * k : b.y - fs * 1.5;
        return (
          <g key={b.id} data-testid="box" data-cls={b.cls}>
            <rect x={b.x} y={b.y} width={b.w} height={b.h} fill={c} fillOpacity={sel ? 0.18 : 0.08}
              stroke="#000" strokeOpacity={0.6} strokeWidth={sel ? 5 : 4} vectorEffect="non-scaling-stroke" />
            <rect x={b.x} y={b.y} width={b.w} height={b.h} fill="none" stroke={c}
              strokeWidth={sel ? 3 : 2} vectorEffect="non-scaling-stroke" strokeDasharray={sel ? "6 3" : undefined} />
            <rect x={b.x} y={ty} width={(tag.length * 0.62 + 0.8) * fs} height={fs * 1.45} fill={c} rx={3 * k} />
            <text x={b.x + 0.4 * fs} y={ty + fs * 1.08} fontSize={fs} fontWeight={700} fill={inkOn(c)}>{tag}</text>
          </g>
        );
      })}
    </>
  );
}

function Overlay({ dims, draft, onChange, selected, setSelected, disabled, cs, zoom, panKey }: {
  dims: Dims; draft: BboxDraft; onChange: (d: BboxDraft, record?: boolean) => void;
  selected: string | null; setSelected: (id: string | null) => void; disabled?: boolean;
  cs: ClassSet; zoom: ZoomCtl; panKey: React.RefObject<boolean>;
}) {
  const { W, H } = dims;
  const ref = useRef<SVGSVGElement>(null);
  const k = useScale(ref, W, zoom.view.z);
  const [g, setG] = useState<Gesture | null>(null);
  const [live, setLive] = useState<Box | null>(null);

  const toLocal = (e: { clientX: number; clientY: number }): Pt => {
    const svg = ref.current!;
    const m = svg.getScreenCTM(); // includes the zoom transform: points come out in source pixels
    if (!m) return { x: 0, y: 0 };
    const p = new DOMPoint(e.clientX, e.clientY).matrixTransform(m.inverse());
    return { x: clamp(p.x, 0, W), y: clamp(p.y, 0, H) };
  };
  const cancel = () => { setG(null); setLive(null); };

  const onDown = (e: RPointerEvent<SVGSVGElement>) => {
    try { ref.current?.setPointerCapture(e.pointerId); } catch { /* synthetic / already released */ }
    if (zoom.pointerDown(e)) { cancel(); return; } // second finger: pinch, drop the half-drawn box
    if (g) return;
    if (e.pointerType === "mouse" && (e.button === 1 || (e.button === 0 && panKey.current))) {
      e.preventDefault();
      setG({ mode: "pan", x: e.clientX, y: e.clientY, pointer: e.pointerId });
      return;
    }
    if (disabled || (e.pointerType === "mouse" && e.button !== 0)) return;
    e.preventDefault();
    const p = toLocal(e);
    const pad = 16 * k;
    const sel = draft.boxes.find((b) => b.id === selected);
    if (sel) {
      const cs4 = corners(sel);
      const h = (Object.keys(cs4) as Handle[]).find((hk) => Math.abs(cs4[hk].x - p.x) <= pad && Math.abs(cs4[hk].y - p.y) <= pad);
      if (h) { setG({ mode: "resize", id: sel.id, handle: h, orig: sel, pointer: e.pointerId }); setLive(sel); return; }
    }
    const hit = hitTest(draft.boxes, p, e.pointerType === "mouse" ? 0 : 6 * k);
    if (hit) {
      setSelected(hit.id);
      setG({ mode: "move", id: hit.id, start: p, orig: hit, moved: false, pointer: e.pointerId });
      setLive(hit);
      return;
    }
    setSelected(null);
    setG({ mode: "draw", start: p, cur: p, pointer: e.pointerId });
  };

  const onMove = (e: RPointerEvent<SVGSVGElement>) => {
    if (zoom.pointerMove(e)) return;
    if (!g || e.pointerId !== g.pointer) return;
    if (g.mode === "pan") {
      zoom.pan(e.clientX - g.x, e.clientY - g.y);
      setG({ ...g, x: e.clientX, y: e.clientY });
      return;
    }
    const p = toLocal(e);
    if (g.mode === "draw") setG({ ...g, cur: p });
    else if (g.mode === "move") {
      const dx = p.x - g.start.x, dy = p.y - g.start.y;
      const moved = g.moved || Math.hypot(dx, dy) > 3 * k;
      if (moved) { setLive(moveBox(g.orig, dx, dy, W, H)); if (!g.moved) setG({ ...g, moved }); }
    } else setLive(resizeBox(g.orig, g.handle, p, W, H));
  };

  const onUp = (e: RPointerEvent<SVGSVGElement>) => {
    if (zoom.pointerUp(e)) return; // a finger that was part of a pinch
    if (!g || e.pointerId !== g.pointer) return;
    if (g.mode === "draw") {
      const r = rectFrom(g.start, toLocal(e), W, H);
      if (!isTooSmall(r)) {
        const b: Box = { id: newId(), ...r, cls: draft.cls };
        onChange({ ...draft, boxes: [...draft.boxes, b] }, true);
        setSelected(b.id);
      } else {
        zoom.tap(e); // a tap, not a box: two quick taps toggle zoom
      }
    } else if (live && (g.mode === "resize" || (g.mode === "move" && g.moved))) {
      onChange({ ...draft, boxes: draft.boxes.map((b) => (b.id === live.id ? live : b)) }, true);
    } else if (g.mode === "move") {
      zoom.tap(e); // a tap on a box (selects it); two quick taps still toggle zoom
    }
    cancel();
  };

  const shown = live ? draft.boxes.map((b) => (b.id === live.id ? live : b)) : draft.boxes;
  const sel = shown.find((b) => b.id === selected);
  const drawRect = g?.mode === "draw" ? rectFrom(g.start, g.cur, W, H) : null;
  const dc = cs.color(draft.cls);

  return (
    <svg
      ref={ref}
      className={`${s.overlay} ${g?.mode === "pan" ? s.panning : ""}`}
      viewBox={`0 0 ${W} ${H}`}
      preserveAspectRatio="none"
      onPointerDown={onDown}
      onPointerMove={onMove}
      onPointerUp={onUp}
      onPointerCancel={(e) => { zoom.pointerUp(e); cancel(); }}
      onAuxClick={(e) => e.preventDefault()}
      data-testid="bbox-canvas"
      data-k={k.toFixed(4)}
      aria-hidden="true"
    >
      <BoxShapes boxes={shown} k={k} selected={selected} cs={cs} />
      {sel && Object.values(corners(sel)).map((c, i) => (
        <g key={i} data-testid="handle">
          <circle cx={c.x} cy={c.y} r={11 * k} fill="#000" fillOpacity={0.35} />
          <circle cx={c.x} cy={c.y} r={7 * k} fill="#fff" stroke={cs.color(sel.cls)} strokeWidth={3} vectorEffect="non-scaling-stroke" />
        </g>
      ))}
      {drawRect && (
        <rect x={drawRect.x} y={drawRect.y} width={drawRect.w} height={drawRect.h} fill={dc} fillOpacity={0.15}
          stroke={dc} strokeWidth={2} strokeDasharray="6 4" vectorEffect="non-scaling-stroke" />
      )}
    </svg>
  );
}

const TrashIcon = () => (
  <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6" /></svg>
);
const UndoIcon = () => (
  <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M9 14L4 9l5-5" /><path d="M4 9h10a6 6 0 0 1 0 12h-3" /></svg>
);

export function BboxEditor({ asset, workerId, project, draft, onChange, onSubmitShortcut, disabled, onMediaStatus }: EditorProps<BboxDraft>) {
  const { t } = useApp();
  const cs = useClasses(project);
  const [selected, setSelected] = useState<string | null>(null);
  const history = useRef<Box[][]>([]);
  const dimsRef = useRef<Dims>({ W: asset.width ?? 800, H: asset.height ?? 600 });
  const zoomRef = useRef<ZoomCtl | null>(null);
  const panKey = useRef(false);
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const change = useCallback((d: BboxDraft, record = false) => {
    if (record) history.current = [...history.current.slice(-49), draftRef.current.boxes];
    onChange(d);
  }, [onChange]);

  const setClass = useCallback((cls: string) => {
    const d = draftRef.current;
    if (selected && d.boxes.some((b) => b.id === selected)) {
      change({ cls, boxes: d.boxes.map((b) => (b.id === selected ? { ...b, cls } : b)) }, true);
    } else change({ ...d, cls });
  }, [selected, change]);

  const del = useCallback((id: string | null) => {
    if (!id) return;
    const d = draftRef.current;
    change({ ...d, boxes: d.boxes.filter((b) => b.id !== id) }, true);
    setSelected(null);
  }, [change]);

  const undo = useCallback(() => {
    const prev = history.current.pop();
    if (prev) { onChange({ ...draftRef.current, boxes: prev }); setSelected(null); }
  }, [onChange]);

  useEffect(() => {
    const onUpKey = (e: KeyboardEvent) => { if (e.key === " ") panKey.current = false; };
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (document.querySelector("[data-sheet-open]")) return; // a sheet (instructions, confirm) has the keyboard
      if (e.key === " ") { panKey.current = true; if (tag !== "BUTTON") e.preventDefault(); return; }
      const z = zoomRef.current;
      if (!e.ctrlKey && !e.metaKey && !e.altKey && z) {
        if (e.key === "+" || e.key === "=") { e.preventDefault(); z.zoomBy(1.5); return; }
        if (e.key === "-" || e.key === "_") { e.preventDefault(); z.zoomBy(1 / 1.5); return; }
        if (e.key === "0") { e.preventDefault(); z.fit(); return; }
      }
      if (disabled) return;
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key === "Enter") { e.preventDefault(); onSubmitShortcut?.(); return; }
      if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); undo(); return; }
      if (mod || e.altKey) return;
      if (/^[1-9]$/.test(e.key)) {
        const c = cs.list[Number(e.key) - 1];
        if (c) { e.preventDefault(); setClass(c.id); }
        return;
      }
      if ((e.key === "Delete" || e.key === "Backspace") && selected) { e.preventDefault(); del(selected); return; }
      if (e.key === "Escape") { setSelected(null); return; }
      const dir: Record<string, [number, number]> = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
      if (dir[e.key] && selected) {
        e.preventDefault();
        const step = e.shiftKey ? 10 : 1;
        const { W, H } = dimsRef.current;
        const d = draftRef.current;
        change({ ...d, boxes: d.boxes.map((b) => (b.id === selected ? moveBox(b, dir[e.key][0] * step, dir[e.key][1] * step, W, H) : b)) }, true);
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("keyup", onUpKey);
    return () => { window.removeEventListener("keydown", onKey); window.removeEventListener("keyup", onUpKey); };
  }, [disabled, selected, setClass, del, undo, change, onSubmitShortcut, cs]);

  return (
    <div className={s.editor}>
      <MediaView asset={asset} workerId={workerId} onStatus={onMediaStatus}>
        {(dims, zoom) => {
          dimsRef.current = dims;
          zoomRef.current = zoom;
          return <Overlay dims={dims} draft={draft} onChange={change} selected={selected} setSelected={setSelected}
            disabled={disabled} cs={cs} zoom={zoom} panKey={panKey} />;
        }}
      </MediaView>
      <p className={s.hint}>{t("drawHint")}</p>

      <DockTools>
        <fieldset className={s.classes} disabled={disabled}>
          <legend className="sr-only">{t("className")}</legend>
          <div className={s.chips} role="radiogroup" aria-label={t("className")} data-testid="class-chips">
            {cs.list.map((c, i) => (
              <ClassChip key={c.id} id={c.id} index={i} cs={cs} active={draft.cls === c.id}
                onPick={() => setClass(c.id)} testId={`class-${c.id}`} />
            ))}
          </div>
        </fieldset>
      </DockTools>

      <div className={s.listHead}>
        <h3 className={s.h3}>{t("boxes")} ({draft.boxes.length})</h3>
        <div className={s.tools}>
          <button type="button" className="btn btn-ghost" onClick={undo} disabled={disabled || !history.current.length}>
            <UndoIcon />{t("undo")}
          </button>
          <button type="button" className="btn btn-ghost" onClick={() => del(selected)} disabled={disabled || !selected}>
            <TrashIcon />{t("deleteSelected")}
          </button>
        </div>
      </div>
      {draft.boxes.length === 0 ? <p className="muted">{t("noBoxes")}</p> : (
        <ul className={s.list}>
          {draft.boxes.map((b, i) => (
            <li key={b.id} className={`${s.item} ${b.id === selected ? s.itemOn : ""}`}>
              <button type="button" className={s.itemMain} onClick={() => setSelected(b.id === selected ? null : b.id)}
                aria-pressed={b.id === selected}>
                <span className={s.swatch} style={{ background: cs.color(b.cls) }} aria-hidden="true" />
                {t("box")} {i + 1} · {cs.label(b.cls)}
                <span className="muted small"> {Math.round(b.w)}×{Math.round(b.h)}</span>
              </button>
              <button type="button" className={s.itemDel} onClick={() => del(b.id)} aria-label={t("deleteBoxN", { n: i + 1 })} disabled={disabled}>
                <TrashIcon />
              </button>
            </li>
          ))}
        </ul>
      )}
      <p className={`${s.shortcuts} muted small`}>{t("shortcuts")}</p>
    </div>
  );
}

export function BboxViewer({ asset, workerId, project, payload, onMediaStatus }: ViewerProps) {
  const { t } = useApp();
  const cs = useClasses(project);
  const boxes = fromPayload(payload);
  return (
    <div className={s.editor}>
      <MediaView asset={asset} workerId={workerId} onStatus={onMediaStatus}>
        {(dims, zoom) => <ViewerOverlay dims={dims} boxes={boxes ?? []} cs={cs} z={zoom.view.z} />}
      </MediaView>
      {boxes === null ? <p className="error">{t("noLabel")}</p> : (
        <>
          <h3 className={s.h3}>{t("boxes")} ({boxes.length})</h3>
          {boxes.length === 0 ? <p className="muted">{t("noBoxes")}</p> : (
            <ul className={s.list}>
              {boxes.map((b, i) => (
                <li key={b.id} className={s.item}>
                  <span className={s.itemMain}>
                    <span className={s.swatch} style={{ background: cs.color(b.cls) }} aria-hidden="true" />
                    {t("box")} {i + 1} · {cs.label(b.cls)}
                    <span className="muted small"> {Math.round(b.w)}×{Math.round(b.h)}</span>
                  </span>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}

function ViewerOverlay({ dims, boxes, cs, z }: { dims: Dims; boxes: Box[]; cs: ClassSet; z: number }) {
  const ref = useRef<SVGSVGElement>(null);
  const k = useScale(ref, dims.W, z);
  return (
    <svg ref={ref} className={`${s.overlay} ${s.passive}`} viewBox={`0 0 ${dims.W} ${dims.H}`} preserveAspectRatio="none" aria-hidden="true">
      <BoxShapes boxes={boxes} k={k} cs={cs} />
    </svg>
  );
}

/** Dashed gray outlines (shape, not only color): "what you drew" next to the colored corrected boxes. */
function GhostShapes({ boxes, k }: { boxes: Box[]; k: number }) {
  return (
    <>
      {boxes.map((b, i) => (
        <g key={b.id} data-testid="ghost-box">
          <rect x={b.x} y={b.y} width={b.w} height={b.h} fill="none" stroke="#fff" strokeOpacity={0.85} strokeWidth={5} vectorEffect="non-scaling-stroke" />
          <rect x={b.x} y={b.y} width={b.w} height={b.h} fill="none" stroke="#333" strokeWidth={2.5} strokeDasharray="7 5" vectorEffect="non-scaling-stroke" />
          <text x={b.x + 4 * k} y={b.y + b.h - 6 * k} fontSize={12 * k} fontWeight={700} fill="#fff" stroke="#000" strokeWidth={3 * k} paintOrder="stroke">{i + 1}</text>
        </g>
      ))}
    </>
  );
}

function DiffOverlay({ dims, before, after, view, cs, z }: { dims: Dims; before: Box[]; after: Box[]; view: DiffProps["view"]; cs: ClassSet; z: number }) {
  const ref = useRef<SVGSVGElement>(null);
  const k = useScale(ref, dims.W, z);
  return (
    <svg ref={ref} className={`${s.overlay} ${s.passive}`} viewBox={`0 0 ${dims.W} ${dims.H}`} preserveAspectRatio="none" aria-hidden="true">
      {view === "both" ? (
        <><GhostShapes boxes={before} k={k} /><BoxShapes boxes={after} k={k} cs={cs} /></>
      ) : (
        <BoxShapes boxes={view === "yours" ? before : after} k={k} cs={cs} />
      )}
    </svg>
  );
}

/** Boxes before and after a correction, on the picture (the same viewer the reviewer uses). */
export function BboxDiff({ asset, workerId, project, before, after, view }: DiffProps) {
  const { t } = useApp();
  const cs = useClasses(project);
  const b = fromPayload(before) ?? [];
  const a = fromPayload(after);
  const v = a === null ? "yours" : view;
  return (
    <div className={s.editor} data-testid="bbox-diff" data-view={v}>
      <MediaView asset={asset} workerId={workerId}>
        {(dims, zoom) => <DiffOverlay dims={dims} before={b} after={a ?? []} view={v} cs={cs} z={zoom.view.z} />}
      </MediaView>
      {a !== null && v === "both" && <p className="muted small" data-testid="diff-legend">{t("baLegendBoxes")}</p>}
    </div>
  );
}
