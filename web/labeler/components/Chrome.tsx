"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { useApp } from "./AppProvider";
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

/** Shown only in demo mode (no CORPUS_API_URL at build time): data comes from an in-memory fake. */
export function DemoBanner() {
  if (!process.env.NEXT_PUBLIC_DEMO_MODE) return null;
  return (
    <div className={s.demo} data-testid="demo-banner">
      Demo data — not connected to a real backend
    </div>
  );
}

export function TopBar() {
  const { lang, setLang, t, workerId } = useApp();
  return (
    <header className={s.bar}>
      <Link href={workerId ? "/home" : "/signin"} className={s.brand} aria-label="Corpus — home">
        <svg width="26" height="26" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="8" fill="#2f6b3a" /><path d="M8 22V10h6M18 22V10h6" stroke="#f3e7b5" strokeWidth="3" fill="none" strokeLinecap="round" /></svg>
        <span>Corpus</span>
      </Link>
      <div className={s.right}>
        <SyncBadge />
        <button type="button" className={s.lang} onClick={() => setLang(lang === "en" ? "es" : "en")}
          aria-label={t("languageLabel")} data-testid="lang-toggle">
          {lang === "en" ? "ES" : "EN"}
        </button>
      </div>
    </header>
  );
}

export function Toasts() {
  const { toasts, dismiss } = useApp();
  return (
    <div className={s.toasts} aria-live="polite" role="status">
      {toasts.map((x) => (
        <div key={x.id} className={`${s.toast} ${s[x.kind]}`}>
          <span>{x.text}</span>
          <button type="button" onClick={() => dismiss(x.id)} aria-label="Dismiss" className={s.x}>✕</button>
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
      <span className="small">{t("timeLeft")}</span>
      <strong role="timer" aria-live="off">{mm}:{ss}</strong>
    </div>
  );
}
