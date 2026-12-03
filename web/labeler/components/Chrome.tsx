"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { LEASE_LOST_CODES } from "@/lib/api";
import { saverOn, setSaver } from "@/lib/dataSaver";
import logo from "@/public/site/brand/corpus.svg";
import { useApp } from "./AppProvider";
import { Sheet } from "./Sheet";
import s from "./Chrome.module.css";

export function SyncBadge() {
  const { pending, online, syncNow, t } = useApp();
  const [busy, setBusy] = useState(false);
  if (!pending && online) return null;
  return (
    <div className={s.badges}>
      {!online && (
        <span className={`${s.pill} ${s.off}`} data-testid="offline-badge" title={t("offline")}>
          <svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round">
            <path d="M2 8.5a15 15 0 0 1 20 0M5.5 12a10 10 0 0 1 13 0M9 15.5a5 5 0 0 1 6 0" /><path d="M3 3l18 18" />
          </svg>
          <span className={s.long}>{t("offline")}</span>
        </span>
      )}
      {pending > 0 && (
        <button type="button" className={`${s.pill} ${s.pending}`} data-testid="pending-badge" aria-live="polite"
          onClick={async () => { setBusy(true); try { await syncNow(); } finally { setBusy(false); } }}
          title={t("syncNow")} aria-busy={busy}>
          <span className={s.dot} aria-hidden="true" />
          <span className={s.long}>{t("pendingSync", { n: pending })}</span>
          <span className={s.short} aria-hidden="true">↻ {pending}</span>
        </button>
      )}
    </div>
  );
}

/**
 * Shown only in demo mode (no CORPUS_API_URL at build time): data comes from an in-memory fake.
 * Local mode (`make local`) also turns NEXT_PUBLIC_DEMO_MODE on for the sign-in screen, but its data
 * is the real backend, so no banner there.
 */
export function DemoBanner() {
  const { t } = useApp();
  if (!process.env.NEXT_PUBLIC_DEMO_MODE || process.env.NEXT_PUBLIC_LOCAL_MODE) return null;
  return (
    <div className={s.demo} data-testid="demo-banner">
      <span className={s.demoTag}>{t("demoTag")}</span>
      <span>{t("demoBanner")}</span>
    </div>
  );
}

/** The small settings sheet: the data saver switch (kept on this phone). */
function SettingsSheet({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { t } = useApp();
  const [on, setOn] = useState(true);
  useEffect(() => { if (open) setOn(saverOn()); }, [open]);
  return (
    <Sheet open={open} onClose={onClose} title={t("settings")} testId="settings-sheet">
      <div className={s.switchRow}>
        <div className={s.switchText}>
          <strong id="saver-label">{t("dataSaver")}</strong>
          <span className="muted small">{t("dataSaverBody")}</span>
        </div>
        <button type="button" role="switch" aria-checked={on} aria-labelledby="saver-label" className={s.switch} data-testid="saver-switch"
          onClick={() => { const v = !on; setOn(v); setSaver(v); }}>
          <span className={s.knob} aria-hidden="true">
            {on ? <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round"><path d="M3 8.5l3.2 3.2L13 5" /></svg>
              : <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round"><path d="M4 8h8" /></svg>}
          </span>
          {on ? t("switchOn") : t("switchOff")}
        </button>
      </div>
    </Sheet>
  );
}

export function TopBar() {
  const { lang, setLang, t, workerId, me } = useApp();
  const [settings, setSettings] = useState(false);
  const total = me?.labels_today ?? 0;
  const line = t("summaryToday", { total, approved: me?.approved_today ?? 0, corrected: me?.corrected_today ?? 0 });
  return (
    <header className={s.barWrap}>
      <div className={s.bar}>
        <Link href={workerId ? "/home" : "/signin"} className={s.brand} aria-label={t("homeLink")}>
          {/* Static import: served from /_next/static, so the service worker keeps it for offline use. */}
          {/* eslint-disable-next-line @next/next/no-img-element -- tiny SVG, no optimizer needed */}
          <img src={logo.src} width={117} height={26} alt="" className={s.logo} />
        </Link>
        <div className={s.right}>
          <SyncBadge />
          {workerId && (
            <>
              <Link href="/work" className={s.iconLink} aria-label={t("myWork")} title={t("myWork")} data-testid="nav-work">
                <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="5" y="3" width="14" height="18" rx="2.5" /><path d="M9 8h6M9 12h6M9 16h3" /></svg>
              </Link>
              <button type="button" className={s.iconLink} onClick={() => setSettings(true)} aria-label={t("settings")} title={t("settings")} data-testid="nav-settings">
                <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 7h10M18 7h2M4 17h2M10 17h10" /><circle cx="16" cy="7" r="2.2" /><circle cx="8" cy="17" r="2.2" /></svg>
              </button>
            </>
          )}
          <button type="button" className={s.lang} onClick={() => setLang(lang === "en" ? "es" : "en")}
            aria-label={t("languageLabel")} data-testid="lang-toggle">
            {lang === "en" ? "ES" : "EN"}
          </button>
        </div>
      </div>
      {workerId && total > 0 && (
        <Link href="/work" className={s.summary} data-testid="daily-summary" aria-label={`${t("today")}: ${line}`}>
          {line}
        </Link>
      )}
      <SettingsSheet open={settings} onClose={() => setSettings(false)} />
    </header>
  );
}

/**
 * An answer that was saved on the phone and later refused by the server: a banner that stays until
 * dismissed (someone who put the phone down must still see it), never a passing toast.
 */
export function RefusedBanner() {
  const { refused, dismissRefused, t } = useApp();
  if (!refused.length) return null;
  return (
    <div className={s.refused} role="alert" data-testid="sync-refused">
      {refused.map((r) => (
        <div key={r.id} className={s.refusedItem}>
          <span className={s.refusedIcon} aria-hidden="true">
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round"><path d="M4 4l8 8M12 4l-8 8" /></svg>
          </span>
          <div className={s.refusedText}>
            <strong>{t("resultRejected")}: {t("syncFailed")}. {r.code === "INVALID_PAYLOAD" ? t("whyInvalid") : LEASE_LOST_CODES.has(r.code) ? t("whyLate") : t("whyRefused")}</strong>
            <span className="small mono">{r.code}: {r.message}</span>
          </div>
          <button type="button" onClick={() => dismissRefused(r.id)} aria-label={t("dismiss")} className={s.x}>
            <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" /></svg>
          </button>
        </div>
      ))}
    </div>
  );
}

export function Toasts() {
  const { toasts, dismiss, t } = useApp();
  return (
    <div className={s.toasts} aria-live="polite" role="status">
      {toasts.map((x) => (
        <div key={x.id} className={`${s.toast} ${s[x.kind]}`} data-testid="toast" data-kind={x.kind}>
          <span>{x.text}</span>
          <button type="button" onClick={() => dismiss(x.id)} aria-label={t("dismiss")} className={s.x}>
            <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" /></svg>
          </button>
        </div>
      ))}
    </div>
  );
}

/** Lease countdown using the server clock offset; calls onExpire once at 0. */
export function LeaseTimer({ expiresAt, offsetMs, onExpire, onWarn }: {
  expiresAt: string; offsetMs: number; onExpire: () => void; onWarn?: (warn: boolean) => void;
}) {
  const { t } = useApp();
  const end = Date.parse(expiresAt);
  const calc = () => end - (Date.now() + offsetMs);
  const [left, setLeft] = useState(calc);
  const fired = useRef(false);
  useEffect(() => {
    fired.current = false;
    const id = setInterval(() => setLeft(end - (Date.now() + offsetMs)), 500);
    return () => clearInterval(id);
  }, [end, offsetMs]);
  useEffect(() => {
    if (left <= 0 && !fired.current) { fired.current = true; onExpire(); }
  }, [left, onExpire]);
  const sec = Math.max(0, Math.ceil(left / 1000));
  const mm = Math.floor(sec / 60), ss = String(sec % 60).padStart(2, "0");
  const warn = sec <= 60;
  useEffect(() => { onWarn?.(warn && sec > 0); }, [warn, sec, onWarn]);
  return (
    <div className={`${s.timer} ${warn ? s.timerWarn : ""}`} data-testid="lease-timer">
      <span className={s.timerLabel}>{t("timeLeft")}</span>
      <strong role="timer" aria-live="off">{mm}:{ss}</strong>
    </div>
  );
}
