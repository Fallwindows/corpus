"use client";
// The picture: one image filling the stage, both labels drawn over it. Solid = the first label, dashed = the second
// (never colour alone), agreeing boxes thin and grey, disagreeing boxes thick with a class tag. Auto-zooms to the
// disagreement on open; a minimap shows where you are; F fits the whole image.
import { useEffect, useMemo, useRef, useState } from "react";
import { useI18n } from "@/lib/i18n";
import type { Box, DecisionCardData } from "@/lib/rapid/types";
import { boxesOf, disagreeingBoxes, focusRegion, imageSize, sidesOf, viewFor, visibleRect, type View } from "@/lib/rapid/view";
import { classColor, classLabel, slotKey } from "./names";

export type Overlay = "both" | "first" | "second";

interface Props {
  card: DecisionCardData;
  overlay: Overlay;
  /** Space is held: show the other side only */
  flip: boolean;
}

interface ViewState { ref: string; fit: boolean; user: View | null }

/** The key to the picture: which line style is which label, and what is currently shown. */
export function Legend({ card, overlay, flip }: Props) {
  const { t } = useI18n();
  const sides = sidesOf(card);
  const mode: Overlay = flip ? (overlay === "second" ? "first" : "second") : overlay;
  return (
    <>
      <div className="rr-legend" aria-label={t("rr.show")} data-testid="legend">
        {sides.first && <span className="rr-key"><i className="sw a" aria-hidden />{t(slotKey(card, sides.first.slot))} <em>({t("rr.legendSolid")})</em></span>}
        {sides.second && <span className="rr-key"><i className="sw b" aria-hidden />{t(slotKey(card, sides.second.slot))} <em>({t("rr.legendDashed")})</em></span>}
      </div>
      {sides.second && mode !== "both" && (
        <span className="rr-showing" data-testid="showing" aria-live="polite">
          {mode === "first" ? t("rr.show.a", { a: t(slotKey(card, sides.first!.slot)), b: "" }) : t("rr.show.b", { a: "", b: t(slotKey(card, sides.second.slot)) })}
        </span>
      )}
    </>
  );
}

export function CardStage({ card, overlay, flip }: Props) {
  const { t, lang } = useI18n();
  const box = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ w: 0, h: 0 });
  const [vs, setVs] = useState<ViewState>({ ref: card.card_ref, fit: false, user: null });
  const [broken, setBroken] = useState<string | null>(null); // presigned links last 15 minutes
  const cur: ViewState = vs.ref === card.card_ref ? vs : { ref: card.card_ref, fit: false, user: null };

  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const ro = new ResizeObserver(() => setSize({ w: el.clientWidth, h: el.clientHeight }));
    ro.observe(el);
    setSize({ w: el.clientWidth, h: el.clientHeight });
    return () => ro.disconnect();
  }, []);

  const { w: W, h: H } = imageSize(card);
  const whole = useMemo(() => ({ x: 0, y: 0, w: W, h: H }), [W, H]);
  const focus = useMemo(() => focusRegion(card), [card]);
  const view: View | null = size.w > 0 && size.h > 0 ? cur.user ?? viewFor(cur.fit ? whole : focus, size.w, size.h) : null;
  const fitScale = size.w > 0 ? viewFor(whole, size.w, size.h).scale : 1;

  // F fits the whole image (again: back to the disagreement); + / - zoom
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
      if ((e.target as HTMLElement | null)?.closest("input,textarea,select,[contenteditable]")) return;
      const k = e.key.toLowerCase();
      if (k === "f") setVs({ ref: card.card_ref, fit: !cur.fit, user: null });
      else if ((k === "+" || k === "=" || k === "-") && view) {
        const f = k === "-" ? 1 / 1.4 : 1.4;
        setVs({ ref: card.card_ref, fit: cur.fit, user: { ...view, scale: Math.min(fitScale * 12, Math.max(fitScale * 0.9, view.scale * f)) } });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [card.card_ref, cur.fit, view, fitScale]);

  // mouse drag pans; touch is left to swipe (decisions-ui-admin.md)
  const drag = useRef<{ x: number; y: number; v: View } | null>(null);
  const onPointerDown = (e: React.PointerEvent) => {
    if (e.pointerType !== "mouse" || e.button !== 0 || !view) return;
    drag.current = { x: e.clientX, y: e.clientY, v: view };
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  };
  const onPointerMove = (e: React.PointerEvent) => {
    const d = drag.current;
    if (!d) return;
    setVs({ ref: card.card_ref, fit: cur.fit, user: { ...d.v, cx: d.v.cx - (e.clientX - d.x) / d.v.scale, cy: d.v.cy - (e.clientY - d.y) / d.v.scale } });
  };
  const onWheel = (e: React.WheelEvent) => {
    if (!view) return;
    const f = e.deltaY < 0 ? 1.15 : 1 / 1.15;
    setVs({ ref: card.card_ref, fit: cur.fit, user: { ...view, scale: Math.min(fitScale * 12, Math.max(fitScale * 0.9, view.scale * f)) } });
  };

  const sides = sidesOf(card);
  const dis = disagreeingBoxes(card);
  const hasComparison = !!card.comparison && card.comparison.detail.kind === "boxes";
  // overlay mode, flipped while Space is held
  const mode: Overlay = flip ? (overlay === "second" ? "first" : "second") : overlay;
  const showFirst = mode !== "second";
  const showSecond = mode !== "first" && !!sides.second;
  const vis = view ? visibleRect(view, size.w, size.h) : null;
  const px = (x: number) => (view && vis ? (x - vis.x) * view.scale : 0);
  const py = (y: number) => (view && vis ? (y - vis.y) * view.scale : 0);
  const classes = card.project.classes;

  const renderSide = (side: "first" | "second") => {
    const label = side === "first" ? sides.first : sides.second;
    const boxes = boxesOf(label);
    if (!label || !view) return null;
    const set = side === "first" ? dis.first : dis.second;
    const role = t(slotKey(card, label.slot));
    return boxes.map((b: Box, i: number) => {
      const bad = hasComparison ? set.has(i) : true; // a lone label is all "in question"
      // an agreeing pair is drawn once, grey, from the first side (the second when only it is shown)
      if (!bad && side === "second" && showFirst) return null;
      const left = px(b.x), top = py(b.y), width = b.w * view.scale, height = b.h * view.scale;
      const cls = bad ? (side === "first" ? "rr-box a bad" : "rr-box b bad") : "rr-box ok";
      return (
        <div key={`${side}${i}`}>
          <div className={cls} style={{ left, top, width, height }} data-side={side} data-bad={bad ? "1" : "0"} />
          {bad && (
            <span className={`rr-tag ${side === "first" ? "a" : "b"}`} style={{ left, top: side === "first" ? top : top + height, transform: side === "first" ? "translateY(-100%)" : "none" }}>
              <i style={{ background: classColor(classes, b.cls) }} aria-hidden />
              {role} · {classLabel(classes, b.cls, lang)}
            </span>
          )}
        </div>
      );
    });
  };

  const showMini = !!view && !!vis && vis.w < W * 0.97;

  return (
    <div
      ref={box}
      className="rr-stage"
      data-testid="stage"
      onPointerDown={onPointerDown}
      onPointerMove={onPointerMove}
      onPointerUp={() => { drag.current = null; }}
      onPointerCancel={() => { drag.current = null; }}
      onWheel={onWheel}
    >
      {card.asset.image_url && broken !== card.card_ref ? (
        // eslint-disable-next-line @next/next/no-img-element
        <img
          key={card.card_ref}
          data-testid="card-image"
          className="rr-img"
          src={card.asset.image_url}
          alt=""
          draggable={false}
          onError={() => setBroken(card.card_ref)}
          style={view ? { left: px(0), top: py(0), width: W * view.scale, height: H * view.scale } : { visibility: "hidden" }}
        />
      ) : (
        <p className="rr-noimg">{t("dd.noImage")}</p>
      )}
      {showFirst && renderSide("first")}
      {showSecond && renderSide("second")}
      {showMini && vis && (
        <div className="rr-mini" aria-label={t("rr.minimap")} data-testid="minimap">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src={card.asset.image_url ?? ""} alt="" draggable={false} />
          <i style={{
            left: `${Math.max(0, (vis.x / W) * 100)}%`, top: `${Math.max(0, (vis.y / H) * 100)}%`,
            width: `${Math.min(100, (vis.w / W) * 100)}%`, height: `${Math.min(100, (vis.h / H) * 100)}%`,
          }} />
        </div>
      )}
    </div>
  );
}
