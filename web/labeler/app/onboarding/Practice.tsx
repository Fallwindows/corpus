"use client";

import { useRef, useState, type PointerEvent as RPointerEvent } from "react";
import { useApp } from "@/components/AppProvider";
import { placeholderDataUrl } from "@/components/MediaView";
import { classNames } from "@/lib/i18n";
import { clamp, isTooSmall, rectFrom, type Box, type Pt } from "@/tasks/bbox/geometry";
import b from "@/tasks/bbox/Bbox.module.css";
// Static import: served from /_next/static (content-hashed, kept by the service worker for offline use).
import photo from "@/public/site/photos/op-cattle-group-sm.a39c17c91a.webp";
import s from "./onboarding.module.css";

/** Same colours as the real tool's first two classes. */
const CLASSES: [string, string][] = [["cow", "#ffb000"], ["calf", "#00c2ff"]];
const colorOf = (c: string) => CLASSES.find(([k]) => k === c)?.[1] ?? "#ffffff";

/**
 * A local-only practice box on a sample photo: no API calls, nothing is saved or sent.
 */
export function Practice() {
  const { t, lang } = useApp();
  const W = photo.width, H = photo.height;
  const ref = useRef<SVGSVGElement>(null);
  const [cls, setCls] = useState("cow");
  const [boxes, setBoxes] = useState<Box[]>([]);
  const [drag, setDrag] = useState<{ start: Pt; cur: Pt; pointer: number } | null>(null);
  const [imgOk, setImgOk] = useState(true);
  const seq = useRef(0);

  const toLocal = (e: RPointerEvent): Pt => {
    const m = ref.current?.getScreenCTM();
    if (!m) return { x: 0, y: 0 };
    const p = new DOMPoint(e.clientX, e.clientY).matrixTransform(m.inverse());
    return { x: clamp(p.x, 0, W), y: clamp(p.y, 0, H) };
  };
  const onDown = (e: RPointerEvent<SVGSVGElement>) => {
    if (drag || (e.pointerType === "mouse" && e.button !== 0)) return;
    e.preventDefault();
    try { ref.current?.setPointerCapture(e.pointerId); } catch { /* synthetic */ }
    const p = toLocal(e);
    setDrag({ start: p, cur: p, pointer: e.pointerId });
  };
  const onMove = (e: RPointerEvent<SVGSVGElement>) => {
    if (drag && e.pointerId === drag.pointer) setDrag({ ...drag, cur: toLocal(e) });
  };
  const onUp = (e: RPointerEvent<SVGSVGElement>) => {
    if (!drag || e.pointerId !== drag.pointer) return;
    const r = rectFrom(drag.start, toLocal(e), W, H);
    if (!isTooSmall(r)) setBoxes((bs) => [...bs, { id: `p${seq.current++}`, ...r, cls }]);
    setDrag(null);
  };

  const live = drag ? rectFrom(drag.start, drag.cur, W, H) : null;
  const k = W / 340; // label size in source px (roughly constant on a phone)

  return (
    <div className={s.practice}>
      <div className={s.practiceHead}>
        <h2 className={s.practiceTitle}>{t("obPracticeTitle")}</h2>
        <span className={s.practiceTag}>{t("obPracticeNote")}</span>
      </div>
      <div className={b.chips} role="radiogroup" aria-label={t("className")}>
        {CLASSES.map(([c, col]) => (
          <button key={c} type="button" role="radio" aria-checked={cls === c}
            className={`${b.chip} ${cls === c ? b.chipOn : ""}`} onClick={() => setCls(c)} data-testid={`practice-class-${c}`}>
            <span className={b.swatch} style={{ background: col }} aria-hidden="true" />
            {classNames[lang][c]}
          </button>
        ))}
      </div>
      <div className={s.photo} style={{ aspectRatio: `${W} / ${H}` }} onContextMenu={(e) => e.preventDefault()}>
        {/* eslint-disable-next-line @next/next/no-img-element -- small static sample; no optimizer round trip */}
        <img src={imgOk ? photo.src : placeholderDataUrl(W, H, t("noPreview"))} alt={t("obPracticeAlt")}
          width={W} height={H} draggable={false} onError={() => setImgOk(false)} className={s.photoImg} />
        <svg ref={ref} className={b.overlay} viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" aria-hidden="true"
          onPointerDown={onDown} onPointerMove={onMove} onPointerUp={onUp} onPointerCancel={() => setDrag(null)}
          data-testid="practice-canvas">
          {boxes.map((bx, n) => {
            const tag = `${n + 1} ${classNames[lang][bx.cls] ?? bx.cls}`;
            const fs = 13 * k;
            const ty = bx.y - fs * 1.5 < 0 ? bx.y + 2 * k : bx.y - fs * 1.5;
            return (
              <g key={bx.id} data-testid="practice-box">
                <rect x={bx.x} y={bx.y} width={bx.w} height={bx.h} fill={colorOf(bx.cls)} fillOpacity={0.1}
                  stroke="#000" strokeOpacity={0.55} strokeWidth={4} vectorEffect="non-scaling-stroke" />
                <rect x={bx.x} y={bx.y} width={bx.w} height={bx.h} fill="none" stroke={colorOf(bx.cls)} strokeWidth={2} vectorEffect="non-scaling-stroke" />
                <rect x={bx.x} y={ty} width={(tag.length * 0.62 + 0.8) * fs} height={fs * 1.45} fill={colorOf(bx.cls)} rx={3 * k} />
                <text x={bx.x + 0.4 * fs} y={ty + fs * 1.08} fontSize={fs} fontWeight={700} fill="#111">{tag}</text>
              </g>
            );
          })}
          {live && (
            <rect x={live.x} y={live.y} width={live.w} height={live.h} fill={colorOf(cls)} fillOpacity={0.15}
              stroke={colorOf(cls)} strokeWidth={2} strokeDasharray="6 4" vectorEffect="non-scaling-stroke" />
          )}
        </svg>
      </div>
      <div className={s.practiceFoot}>
        <p className={boxes.length ? s.good : "muted"} aria-live="polite" data-testid="practice-status">
          {boxes.length ? `${t("obPracticeCount", { n: boxes.length })} · ${t("obPracticeGood")}` : t("obPracticeHint")}
        </p>
        <button type="button" className="btn btn-ghost" onClick={() => setBoxes([])} disabled={!boxes.length}>
          {t("obPracticeClear")}
        </button>
      </div>
    </div>
  );
}
