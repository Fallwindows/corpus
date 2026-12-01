"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { AssetView } from "@/lib/api";
import { useApp } from "./AppProvider";
import s from "./MediaView.module.css";

export interface Dims { W: number; H: number }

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

/**
 * Renders protected media (no context menu, no drag-to-save, no iOS long-press callout) with a faint
 * full-worker-id watermark, sized to the asset's aspect ratio. `children(dims)` is drawn on top
 * (the box layer) only when the media is usable for labeling.
 */
export function MediaView({ asset, workerId, children, onStatus, maxVh = 62 }: {
  asset: AssetView; workerId: string; children?: (d: Dims) => ReactNode;
  onStatus?: (st: MediaStatus) => void; maxVh?: number;
}) {
  const { t } = useApp();
  const url = asset.media_url || asset.thumb_url;
  const [status, setStatus] = useState<MediaStatus>(url ? "loading" : "placeholder");
  const [attempt, setAttempt] = useState(0);
  const [natural, setNatural] = useState<Dims | null>(null);
  const isVideo = asset.media_type === "video";
  const dims: Dims = asset.width && asset.height ? { W: asset.width, H: asset.height } : natural ?? FALLBACK;
  const placeholder = useMemo(() => placeholderDataUrl(dims.W, dims.H, t("noPreview")), [dims.W, dims.H, t]);
  const wm = useMemo(() => watermarkUrl(`${workerId} · ${new Date().toISOString().slice(0, 10)}`), [workerId]);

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

  const usable = status === "ok" || status === "placeholder";

  return (
    <div
      className={s.frame}
      style={{ aspectRatio: `${dims.W} / ${dims.H}`, width: `min(100%, calc(${maxVh}dvh * ${dims.W / dims.H}))` }}
      onContextMenu={block}
      onDragStart={block}
      data-testid="media"
      data-status={status}
    >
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
          className={s.media}
          src={url!}
          alt=""
          draggable={false}
          referrerPolicy="no-referrer"
          onError={() => setStatus("error")}
          onLoad={(e) => {
            const im = e.currentTarget;
            if (im.naturalWidth && im.naturalHeight) setNatural({ W: im.naturalWidth, H: im.naturalHeight });
            setStatus("ok");
          }}
        />
      )}
      {!isVideo && usable && children?.(dims)}
      {status === "error" && (
        <div className={s.failed} role="alert" data-testid="media-error">
          <p>{t("mediaFailed")}</p>
          <button type="button" className="btn" onClick={() => { setStatus("loading"); setAttempt((a) => a + 1); }}>
            {t("tryAgain")}
          </button>
        </div>
      )}
      <div className={s.watermark} style={{ backgroundImage: wm }} aria-hidden="true" />
    </div>
  );
}
