"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AssetView } from "@/lib/api";
import { needsOriginal } from "@/lib/zoom";
import { useZoom, type ZoomCtl } from "./useZoom";
import { useApp } from "./AppProvider";
import s from "./MediaView.module.css";

export interface Dims { W: number; H: number }
export type { ZoomCtl };

/**
 * - loading: real media is loading (labeling not allowed yet)
 * - ok: real media shown
 * - placeholder: the asset has NO media URL (dev / not yet transcoded): a generated placeholder is
 *   shown at the asset's size so the tool stays usable
 * - error: a real URL failed to load (weak signal, expired signed URL): labeling is blocked, the
 *   user can retry or skip — we never let someone label a blank image by accident
 */
export type MediaStatus = "loading" | "ok" | "placeholder" | "error";

const FALLBACK: Dims = { W: 800, H: 600 };

/** Generated placeholder so the box tool stays usable when media is missing (dev / failed load). */
export function placeholderDataUrl(W: number, H: number, label: string): string {
  const step = Math.max(40, Math.round(Math.min(W, H) / 8));
  const lines: string[] = [];
  for (let x = step; x < W; x += step) lines.push(`<line x1="${x}" y1="0" x2="${x}" y2="${H}"/>`);
  for (let y = step; y < H; y += step) lines.push(`<line x1="0" y1="${y}" x2="${W}" y2="${y}"/>`);
  const fs = Math.round(Math.min(W, H) / 18);
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">`
    + `<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#EEF1FC"/><stop offset="1" stop-color="#D3D9F2"/></linearGradient></defs>`
    + `<rect width="${W}" height="${H}" fill="url(#g)"/><g stroke="#3048C6" stroke-opacity=".12" stroke-width="1">${lines.join("")}</g>`
    + `<text x="50%" y="50%" text-anchor="middle" dominant-baseline="middle" font-family="system-ui,sans-serif" font-size="${fs}" fill="#3A4370">${escapeXml(label)}</text>`
    + `<text x="50%" y="${50 + 100 / 18 * 1.6}%" text-anchor="middle" font-family="system-ui,sans-serif" font-size="${Math.round(fs * 0.6)}" fill="#3A4370">${W} × ${H}</text></svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

function escapeXml(v: string) {
  return v.replace(/[<>&"']/g, (c) => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;", '"': "&quot;", "'": "&apos;" })[c]!);
}

function watermarkUrl(text: string): string {
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="420" height="200">`
    + `<text x="12" y="120" transform="rotate(-20 210 100)" font-family="system-ui,sans-serif" font-size="13" `
    + `fill="#ffffff" fill-opacity=".2" stroke="#000000" stroke-opacity=".08" stroke-width=".6">${escapeXml(text)}</text></svg>`;
  return `url("data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}")`;
}

const block = (e: { preventDefault: () => void }) => e.preventDefault();

/** AssetView plus the 1280 px work rendition the lease will carry (ui-stage plan, step 4). Optional until the API sends it. */
type AssetWithWork = AssetView & { work_url?: string | null };

/** URLs for progressive loading: blurred thumbnail -> work rendition (or original) -> original when zoomed in. */
export function mediaSources(asset: AssetView) {
  const work = (asset as AssetWithWork).work_url || null;
  const original = asset.media_url || null;
  // Without the asset's own size we must read it from the ORIGINAL, never from the work rendition
  // (boxes are stored in original-image pixels), so the work image is only used when the size is known.
  const useWork = !!work && !!asset.width && !!asset.height;
  const main = (useWork ? work : original) || asset.thumb_url || null;
  const thumb = asset.thumb_url && asset.thumb_url !== main ? asset.thumb_url : null;
  return { thumb, main, original: useWork && original && original !== main ? original : null };
}

/**
 * Renders protected media (no context menu, no drag-to-save, no iOS long-press callout) with a faint
 * full-worker-id watermark, sized to the asset's aspect ratio. Images can be zoomed and panned
 * (pinch, ctrl/cmd+wheel or trackpad pinch, double-tap, the zoom button). `children(dims, zoom)` is
 * drawn on top, inside the zoomed stage, only when the media is usable for labeling; a child that
 * wants gestures of its own (the box tool) feeds its pointer events through `zoom` first.
 */
export function MediaView({ asset, workerId, children, onStatus, maxVh = 62 }: {
  asset: AssetView; workerId: string; children?: (d: Dims, zoom: ZoomCtl) => ReactNode;
  onStatus?: (st: MediaStatus) => void; maxVh?: number;
}) {
  const { t } = useApp();
  const src = mediaSources(asset);
  const url = src.main;
  const [status, setStatus] = useState<MediaStatus>(url ? "loading" : "placeholder");
  const [attempt, setAttempt] = useState(0);
  const [natural, setNatural] = useState<Dims | null>(null);
  const [mainW, setMainW] = useState<number | null>(null);
  const [wantOriginal, setWantOriginal] = useState(false);
  const [originalOk, setOriginalOk] = useState(false);
  const isVideo = asset.media_type === "video";
  const dims: Dims = asset.width && asset.height ? { W: asset.width, H: asset.height } : natural ?? FALLBACK;
  const placeholder = useMemo(() => placeholderDataUrl(dims.W, dims.H, t("noPreview")), [dims.W, dims.H, t]);
  const wm = useMemo(() => watermarkUrl(`${workerId} · ${new Date().toISOString().slice(0, 10)}`), [workerId]);
  const frameRef = useRef<HTMLDivElement>(null);
  const zoom = useZoom(frameRef, !isVideo);
  const { view } = zoom;

  // Reset only when the URL actually changes — NOT on mount: a cached image can fire onLoad before
  // effects run, and resetting then would leave the status stuck at "loading".
  const prevUrl = useRef(url);
  useEffect(() => {
    if (prevUrl.current === url) return;
    prevUrl.current = url;
    setStatus(url ? "loading" : "placeholder");
    setAttempt(0);
  }, [url]);
  useEffect(() => { onStatus?.(status); }, [status, onStatus]);

  // Fetch the original only once the person zooms the work rendition past 100 % (never before).
  useEffect(() => {
    if (!src.original || wantOriginal || view.z <= 1.001) return;
    const fw = frameRef.current?.clientWidth ?? 0;
    if (needsOriginal(fw * view.z, window.devicePixelRatio || 1, mainW)) setWantOriginal(true);
  }, [src.original, wantOriginal, view.z, mainW]);

  const usable = status === "ok" || status === "placeholder";
  const stageStyle = view.z > 1.001 || view.tx || view.ty
    ? { transform: `translate(${view.tx}px, ${view.ty}px) scale(${view.z})` } : undefined;

  return (
    <div
      ref={frameRef}
      className={s.frame}
      style={{ aspectRatio: `${dims.W} / ${dims.H}`, width: `min(100%, calc(${maxVh}dvh * ${dims.W / dims.H}))` }}
      onContextMenu={block}
      onDragStart={block}
      data-testid="media"
      data-status={status}
      data-zoom={view.z.toFixed(2)}
      data-src={originalOk ? "original" : status === "ok" ? "main" : "thumb"}
    >
      <div className={s.stage} style={stageStyle}>
        {status === "loading" && src.thumb && !isVideo && (
          // eslint-disable-next-line @next/next/no-img-element -- signed, short-lived URLs; no optimizer
          <img className={`${s.media} ${s.blur}`} src={src.thumb} alt="" draggable={false} referrerPolicy="no-referrer" aria-hidden="true" />
        )}
        {status === "error" ? null : status === "placeholder" ? (
          // eslint-disable-next-line @next/next/no-img-element -- generated data: URL
          <img className={s.media} src={placeholder} alt={t("noPreview")} draggable={false} />
        ) : isVideo ? (
          <video
            key={attempt}
            className={s.media}
            src={url!}
            controls
            playsInline
            preload="metadata"
            controlsList="nodownload noremoteplayback noplaybackrate"
            disablePictureInPicture
            onLoadedMetadata={() => setStatus("ok")}
            onError={() => setStatus("error")}
            onContextMenu={block}
            data-testid="video"
          />
        ) : (
          // eslint-disable-next-line @next/next/no-img-element -- signed, short-lived URLs; no optimizer
          <img
            key={attempt}
            className={`${s.media} ${status === "loading" ? s.hidden : ""}`}
            src={url!}
            alt=""
            draggable={false}
            referrerPolicy="no-referrer"
            onError={() => setStatus("error")}
            onLoad={(e) => {
              const im = e.currentTarget;
              if (im.naturalWidth && im.naturalHeight) {
                setMainW(im.naturalWidth);
                if (!src.original) setNatural({ W: im.naturalWidth, H: im.naturalHeight });
              }
              setStatus("ok");
            }}
          />
        )}
        {wantOriginal && src.original && status === "ok" && (
          // eslint-disable-next-line @next/next/no-img-element -- signed, short-lived URLs; no optimizer
          <img className={`${s.media} ${originalOk ? "" : s.hidden}`} src={src.original} alt="" draggable={false}
            referrerPolicy="no-referrer" onLoad={() => setOriginalOk(true)} onError={() => setWantOriginal(false)} data-testid="media-original" />
        )}
        {!isVideo && usable && <PanLayer zoom={zoom} />}
        {!isVideo && usable && children?.(dims, zoom)}
      </div>
      {status === "error" && (
        <div className={s.failed} role="alert" data-testid="media-error">
          <p>{t("mediaFailed")}</p>
          <button type="button" className="btn" onClick={() => { setStatus("loading"); setAttempt((a) => a + 1); }}>
            {t("tryAgain")}
          </button>
        </div>
      )}
      <div className={s.watermark} style={{ backgroundImage: wm }} aria-hidden="true" />
      {!isVideo && usable && (
        <button type="button" className={s.zoomBtn} data-testid="zoom-toggle"
          onClick={() => (zoom.zoomed ? zoom.fit() : zoom.zoomBy(2))}
          aria-label={zoom.zoomed ? t("zoomFit") : t("zoomIn")} title={zoom.zoomed ? t("zoomFit") : t("zoomIn")}>
          {zoom.zoomed ? (
            <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5" /></svg>
          ) : (
            <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round"><circle cx="10.5" cy="10.5" r="6.5" /><path d="M15.5 15.5L21 21M10.5 7.5v6M7.5 10.5h6" /></svg>
          )}
        </button>
      )}
    </div>
  );
}

/**
 * Gesture layer under any overlay: one finger / mouse drag pans while zoomed, two fingers pinch,
 * double-tap toggles zoom. Overlays that draw (the box tool) sit above it and handle their own.
 */
function PanLayer({ zoom }: { zoom: ZoomCtl }) {
  const drag = useRef<{ id: number; x: number; y: number; moved: boolean } | null>(null);
  return (
    <div
      className={s.panLayer}
      data-zoomed={zoom.zoomed || undefined}
      onPointerDown={(e) => {
        try { e.currentTarget.setPointerCapture(e.pointerId); } catch { /* synthetic */ }
        if (zoom.pointerDown(e)) { drag.current = null; return; }
        drag.current = { id: e.pointerId, x: e.clientX, y: e.clientY, moved: false };
      }}
      onPointerMove={(e) => {
        if (zoom.pointerMove(e)) return;
        const d = drag.current;
        if (!d || d.id !== e.pointerId) return;
        const dx = e.clientX - d.x, dy = e.clientY - d.y;
        if (!d.moved && Math.hypot(dx, dy) < 4) return;
        d.moved = true;
        if (zoom.zoomed) zoom.pan(dx, dy);
        d.x = e.clientX; d.y = e.clientY;
      }}
      onPointerUp={(e) => {
        const swallowed = zoom.pointerUp(e);
        const d = drag.current;
        drag.current = null;
        if (!swallowed && d && d.id === e.pointerId && !d.moved) zoom.tap(e);
      }}
      onPointerCancel={(e) => { zoom.pointerUp(e); drag.current = null; }}
      aria-hidden="true"
    />
  );
}
