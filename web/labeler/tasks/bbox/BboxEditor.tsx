"use client";

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type PointerEvent as RPointerEvent } from "react";
import { useApp } from "@/components/AppProvider";
import { MediaView, type Dims } from "@/components/MediaView";
import { classNames } from "@/lib/i18n";
import type { EditorProps, ViewerProps } from "../types";
import { clamp, corners, fromPayload, hitTest, isTooSmall, moveBox, rectFrom, resizeBox, type Box, type Handle, type Pt } from "./geometry";
import s from "./Bbox.module.css";

export interface BboxDraft { boxes: Box[]; cls: string }

export const BBOX_CLASSES: string[] = (process.env.NEXT_PUBLIC_BBOX_CLASSES || "cow,calf,horse,sheep,goat,dog,person,vehicle,other")
  .split(",").map((c) => c.trim()).filter(Boolean);

const COLORS = ["#ffb000", "#00c2ff", "#ff5d8f", "#7cff6b", "#c58cff", "#ff7a2f", "#2fffd0", "#fff35c", "#ffffff"];
export const colorFor = (cls: string) => COLORS[Math.max(0, BBOX_CLASSES.indexOf(cls)) % COLORS.length];

let seq = 0;
const newId = () => `b${Date.now().toString(36)}${(seq++).toString(36)}`;

type Gesture =
  | { mode: "draw"; start: Pt; cur: Pt; pointer: number }
  | { mode: "move"; id: string; start: Pt; orig: Box; moved: boolean; pointer: number }
  | { mode: "resize"; id: string; handle: Handle; orig: Box; pointer: number };

function useClassLabel() {
  const { lang } = useApp();
  return useCallback((c: string) => classNames[lang][c] ?? c, [lang]);
}

/** Source-px per CSS px of the overlay, so handles/labels stay a constant on-screen size. */
function useScale(ref: React.RefObject<SVGSVGElement | null>, W: number) {
  const [k, setK] = useState(1);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const update = () => setK(el.clientWidth ? W / el.clientWidth : 1);
    update();
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref, W]);
  return k;
}

function BoxShapes({ boxes, k, selected, label }: { boxes: Box[]; k: number; selected?: string | null; label: (c: string) => string }) {
  return (
    <>
      {boxes.map((b, i) => {
        const c = colorFor(b.cls);
        const sel = b.id === selected;
        const fs = 13 * k;
        const tag = `${i + 1} ${label(b.cls)}`;
        const ty = b.y - fs * 1.5 < 0 ? b.y + 2 * k : b.y - fs * 1.5;
        return (
          <g key={b.id} data-testid="box">
            <rect x={b.x} y={b.y} width={b.w} height={b.h} fill={c} fillOpacity={sel ? 0.18 : 0.08}
              stroke="#000" strokeOpacity={0.6} strokeWidth={sel ? 5 : 4} vectorEffect="non-scaling-stroke" />
            <rect x={b.x} y={b.y} width={b.w} height={b.h} fill="none" stroke={c}
              strokeWidth={sel ? 3 : 2} vectorEffect="non-scaling-stroke" strokeDasharray={sel ? "6 3" : undefined} />
            <rect x={b.x} y={ty} width={(tag.length * 0.62 + 0.8) * fs} height={fs * 1.45} fill={c} rx={3 * k} />
            <text x={b.x + 0.4 * fs} y={ty + fs * 1.08} fontSize={fs} fontWeight={700} fill="#111">{tag}</text>
          </g>
        );
      })}
    </>
  );
}

function Overlay({ dims, draft, onChange, selected, setSelected, disabled }: {
  dims: Dims; draft: BboxDraft; onChange: (d: BboxDraft, record?: boolean) => void;
  selected: string | null; setSelected: (id: string | null) => void; disabled?: boolean;
}) {
  const { W, H } = dims;
  const ref = useRef<SVGSVGElement>(null);
  const k = useScale(ref, W);
  const [g, setG] = useState<Gesture | null>(null);
  const [live, setLive] = useState<Box | null>(null);
  const label = useClassLabel();

  const toLocal = (e: RPointerEvent): Pt => {
    const svg = ref.current!;
    const m = svg.getScreenCTM();
    if (!m) return { x: 0, y: 0 };
    const p = new DOMPoint(e.clientX, e.clientY).matrixTransform(m.inverse());
    return { x: clamp(p.x, 0, W), y: clamp(p.y, 0, H) };
  };

  const onDown = (e: RPointerEvent<SVGSVGElement>) => {
    if (disabled || g || (e.pointerType === "mouse" && e.button !== 0)) return;
    e.preventDefault();
    try { ref.current?.setPointerCapture(e.pointerId); } catch { /* synthetic / already released */ }
    const p = toLocal(e);
    const pad = 16 * k;
    const sel = draft.boxes.find((b) => b.id === selected);
    if (sel) {
      const cs = corners(sel);
      const h = (Object.keys(cs) as Handle[]).find((hk) => Math.abs(cs[hk].x - p.x) <= pad && Math.abs(cs[hk].y - p.y) <= pad);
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
    if (!g || e.pointerId !== g.pointer) return;
    const p = toLocal(e);
    if (g.mode === "draw") setG({ ...g, cur: p });
    else if (g.mode === "move") {
      const dx = p.x - g.start.x, dy = p.y - g.start.y;
      const moved = g.moved || Math.hypot(dx, dy) > 3 * k;
      if (moved) { setLive(moveBox(g.orig, dx, dy, W, H)); if (!g.moved) setG({ ...g, moved }); }
    } else setLive(resizeBox(g.orig, g.handle, p, W, H));
  };

  const onUp = (e: RPointerEvent<SVGSVGElement>) => {
    if (!g || e.pointerId !== g.pointer) return;
    if (g.mode === "draw") {
      const r = rectFrom(g.start, toLocal(e), W, H);
      if (!isTooSmall(r)) {
        const b: Box = { id: newId(), ...r, cls: draft.cls };
        onChange({ ...draft, boxes: [...draft.boxes, b] }, true);
        setSelected(b.id);
      }
    } else if (live && (g.mode === "resize" || g.moved)) {
      onChange({ ...draft, boxes: draft.boxes.map((b) => (b.id === live.id ? live : b)) }, true);
    }
    setG(null);
    setLive(null);
  };

  const shown = live ? draft.boxes.map((b) => (b.id === live.id ? live : b)) : draft.boxes;
  const sel = shown.find((b) => b.id === selected);
  const drawRect = g?.mode === "draw" ? rectFrom(g.start, g.cur, W, H) : null;

  return (
    <svg
      ref={ref}
      className={s.overlay}
      viewBox={`0 0 ${W} ${H}`}
      preserveAspectRatio="none"
      onPointerDown={onDown}
      onPointerMove={onMove}
      onPointerUp={onUp}
      onPointerCancel={() => { setG(null); setLive(null); }}
      data-testid="bbox-canvas"
      aria-hidden="true"
    >
      <BoxShapes boxes={shown} k={k} selected={selected} label={label} />
      {sel && Object.values(corners(sel)).map((c, i) => (
        <g key={i}>
          <circle cx={c.x} cy={c.y} r={11 * k} fill="#000" fillOpacity={0.35} />
          <circle cx={c.x} cy={c.y} r={7 * k} fill="#fff" stroke={colorFor(sel.cls)} strokeWidth={3} vectorEffect="non-scaling-stroke" />
        </g>
      ))}
      {drawRect && (
        <rect x={drawRect.x} y={drawRect.y} width={drawRect.w} height={drawRect.h} fill={colorFor(draft.cls)} fillOpacity={0.15}
          stroke={colorFor(draft.cls)} strokeWidth={2} strokeDasharray="6 4" vectorEffect="non-scaling-stroke" />
      )}
    </svg>
  );
}

export function BboxEditor({ asset, workerId, draft, onChange, onSubmitShortcut, disabled, onMediaStatus }: EditorProps<BboxDraft>) {
  const { t } = useApp();
  const label = useClassLabel();
  const [selected, setSelected] = useState<string | null>(null);
  const history = useRef<Box[][]>([]);
  const dimsRef = useRef<Dims>({ W: asset.width ?? 800, H: asset.height ?? 600 });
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
    if (disabled) return;
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key === "Enter") { e.preventDefault(); onSubmitShortcut?.(); return; }
      if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); undo(); return; }
      if (mod || e.altKey) return;
      if (/^[1-9]$/.test(e.key)) {
        const c = BBOX_CLASSES[Number(e.key) - 1];
        if (c) { e.preventDefault(); setClass(c); }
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
    return () => window.removeEventListener("keydown", onKey);
  }, [disabled, selected, setClass, del, undo, change, onSubmitShortcut]);

  return (
    <div className={s.editor}>
      <MediaView asset={asset} workerId={workerId} onStatus={onMediaStatus}>
        {(dims) => {
          dimsRef.current = dims;
          return <Overlay dims={dims} draft={draft} onChange={change} selected={selected} setSelected={setSelected} disabled={disabled} />;
        }}
      </MediaView>
      <p className={s.hint}>{t("drawHint")}</p>

      <fieldset className={s.classes} disabled={disabled}>
        <legend className={s.legend}>{t("className")}</legend>
        <div className={s.chips} role="radiogroup" aria-label={t("className")}>
          {BBOX_CLASSES.map((c, i) => {
            const active = draft.cls === c;
            return (
              <button key={c} type="button" role="radio" aria-checked={active}
                className={`${s.chip} ${active ? s.chipOn : ""}`} onClick={() => setClass(c)} data-testid={`class-${c}`}>
                <span className={s.swatch} style={{ background: colorFor(c) }} aria-hidden="true" />
                {label(c)}
                {i < 9 && <kbd className={s.kbd} aria-hidden="true">{i + 1}</kbd>}
              </button>
            );
          })}
        </div>
      </fieldset>

      <div className={s.listHead}>
        <h3 className={s.h3}>{t("boxes")} ({draft.boxes.length})</h3>
        <div className={s.tools}>
          <button type="button" className="btn btn-ghost" onClick={undo} disabled={disabled || !history.current.length}>{t("undo")}</button>
          <button type="button" className="btn btn-ghost" onClick={() => del(selected)} disabled={disabled || !selected}>{t("deleteSelected")}</button>
        </div>
      </div>
      {draft.boxes.length === 0 ? <p className="muted">{t("noBoxes")}</p> : (
        <ul className={s.list}>
          {draft.boxes.map((b, i) => (
            <li key={b.id} className={`${s.item} ${b.id === selected ? s.itemOn : ""}`}>
              <button type="button" className={s.itemMain} onClick={() => setSelected(b.id === selected ? null : b.id)}
                aria-pressed={b.id === selected}>
                <span className={s.swatch} style={{ background: colorFor(b.cls) }} aria-hidden="true" />
                {t("box")} {i + 1} · {label(b.cls)}
                <span className="muted small"> {Math.round(b.w)}×{Math.round(b.h)}</span>
              </button>
              <button type="button" className={s.itemDel} onClick={() => del(b.id)} aria-label={`${t("deleteBox")} ${i + 1}`} disabled={disabled}>
                ✕
              </button>
            </li>
          ))}
        </ul>
      )}
      <p className={`${s.shortcuts} muted small`}>{t("shortcuts")}</p>
    </div>
  );
}

export function BboxViewer({ asset, workerId, payload, onMediaStatus }: ViewerProps) {
  const { t } = useApp();
  const label = useClassLabel();
  const boxes = fromPayload(payload);
  return (
    <div className={s.editor}>
      <MediaView asset={asset} workerId={workerId} onStatus={onMediaStatus}>
        {(dims) => <ViewerOverlay dims={dims} boxes={boxes ?? []} label={label} />}
      </MediaView>
      {boxes === null ? <p className="error">{t("noLabel")}</p> : (
        <>
          <h3 className={s.h3}>{t("boxes")} ({boxes.length})</h3>
          {boxes.length === 0 ? <p className="muted">{t("noBoxes")}</p> : (
            <ul className={s.list}>
              {boxes.map((b, i) => (
                <li key={b.id} className={s.item}>
                  <span className={s.itemMain}>
                    <span className={s.swatch} style={{ background: colorFor(b.cls) }} aria-hidden="true" />
                    {t("box")} {i + 1} · {label(b.cls)}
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

function ViewerOverlay({ dims, boxes, label }: { dims: Dims; boxes: Box[]; label: (c: string) => string }) {
  const ref = useRef<SVGSVGElement>(null);
  const k = useScale(ref, dims.W);
  return (
    <svg ref={ref} className={s.overlay} style={{ cursor: "default" }} viewBox={`0 0 ${dims.W} ${dims.H}`} preserveAspectRatio="none" aria-hidden="true">
      <BoxShapes boxes={boxes} k={k} label={label} />
    </svg>
  );
}
