"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { getMe, sendEntry, setTimezone, type WorkerStatusView } from "@/lib/api";
import { detectLang, format, messages, type Lang, type MsgKey } from "@/lib/i18n";
import { IdbStore } from "@/lib/idbStore";
import { MemoryStore, Outbox, type Outcome, type OutboxStore } from "@/lib/outbox";
import { KEYS, lsGet, lsSet } from "@/lib/storage";

export const DEFAULT_PROJECT = process.env.NEXT_PUBLIC_CORPUS_PROJECT_ID || "00000000-0000-4000-8000-000000000001";

export interface Toast { id: number; kind: "info" | "ok" | "warn" | "error"; text: string }

interface Ctx {
  lang: Lang;
  setLang: (l: Lang) => void;
  t: (k: MsgKey, vars?: Record<string, string | number>) => string;
  workerId: string | null;
  projectId: string;
  signIn: (workerId: string, projectId?: string) => void;
  signOut: () => void;
  outbox: Outbox;
  pending: number;
  online: boolean;
  syncNow: () => Promise<void>;
  toasts: Toast[];
  toast: (kind: Toast["kind"], text: string) => void;
  dismiss: (id: number) => void;
  /** Saved answers the server later refused: shown until dismissed ("Not accepted: why"). */
  refused: Refused[];
  dismissRefused: (id: number) => void;
  /** /me: status, trial size, today's counts, unseen feedback (null until loaded, or offline on first open) */
  me: WorkerStatusView | null;
  refreshMe: () => Promise<WorkerStatusView | null>;
  /** the project's trial size from /me, cached for offline; a default until the first answer */
  trialSize: number;
}

const DEFAULT_TRIAL_SIZE = 100;

export interface Refused { id: number; code: string; message: string }

const AppCtx = createContext<Ctx | null>(null);

export function useApp(): Ctx {
  const c = useContext(AppCtx);
  if (!c) throw new Error("useApp outside AppProvider");
  return c;
}

function makeStore(): OutboxStore {
  try {
    if (typeof indexedDB !== "undefined") return new IdbStore();
  } catch { /* fall through */ }
  return new MemoryStore();
}

export function AppProvider({ children }: { children: ReactNode }) {
  const [mounted, setMounted] = useState(false);
  const [lang, setLangState] = useState<Lang>("en");
  const [workerId, setWorkerId] = useState<string | null>(null);
  const [projectId, setProjectId] = useState(DEFAULT_PROJECT);
  const [pending, setPending] = useState(0);
  const [online, setOnline] = useState(true);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [refused, setRefused] = useState<Refused[]>([]);
  const [me, setMe] = useState<WorkerStatusView | null>(null);
  const [trialCached, setTrialCached] = useState<number | null>(null);
  const toastId = useRef(0);
  const outbox = useMemo(() => new Outbox(makeStore(), sendEntry), []);

  const langRef = useRef<Lang>("en");
  langRef.current = lang;
  const t = useCallback((k: MsgKey, vars?: Record<string, string | number>) => format(messages[lang][k], vars), [lang]);

  const tRef = useRef(t);
  tRef.current = t;

  const toast = useCallback((kind: Toast["kind"], text: string) => {
    const id = ++toastId.current;
    setToasts((ts) => [...ts.slice(-3), { id, kind, text }]);
    setTimeout(() => setToasts((ts) => ts.filter((x) => x.id !== id)), kind === "error" ? 10_000 : 5_000);
  }, []);
  const dismiss = useCallback((id: number) => setToasts((ts) => ts.filter((x) => x.id !== id)), []);

  useEffect(() => {
    const saved = lsGet(KEYS.lang) as Lang | null;
    const l = saved === "en" || saved === "es" ? saved : detectLang(navigator.languages ?? [navigator.language]);
    setLangState(l);
    setWorkerId(lsGet(KEYS.worker));
    setProjectId(lsGet(KEYS.project) || DEFAULT_PROJECT);
    setOnline(navigator.onLine);
    setMounted(true);
  }, []);

  useEffect(() => { document.documentElement.lang = lang; }, [lang]);

  // /me: counters for the header, the real trial size, and the one-time timezone.
  const meBusy = useRef(false);
  const refreshMe = useCallback(async (): Promise<WorkerStatusView | null> => {
    if (!workerId || meBusy.current) return null;
    meBusy.current = true;
    try {
      const m = await getMe(workerId);
      setMe(m);
      if (typeof m.trial_size === "number") { lsSet(KEYS.trialSize(workerId), String(m.trial_size)); setTrialCached(m.trial_size); }
      // Set once, from the browser, when the server has none. (Never decided from a local flag.)
      if (m.timezone === null) {
        try {
          const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
          if (tz) { await setTimezone(workerId, tz); setMe((cur) => (cur ? { ...cur, timezone: tz } : cur)); }
        } catch { /* try again on the next refresh */ }
      }
      return m;
    } catch { return null; } finally { meBusy.current = false; }
  }, [workerId]);
  useEffect(() => {
    setMe(null);
    if (!workerId) return;
    const c = Number(lsGet(KEYS.trialSize(workerId)));
    setTrialCached(Number.isFinite(c) && c > 0 ? c : null);
    void refreshMe();
  }, [workerId, refreshMe]);

  const refreshPending = useCallback(async () => {
    try { setPending((await outbox.pending(workerId ?? undefined)).length); } catch { /* ignore */ }
  }, [outbox, workerId]);

  // Background sync loop: flush on online / visibility / timer. Never gated on navigator.onLine
  // (it lies on captive portals and weak signal) — we just attempt and back off.
  useEffect(() => {
    if (!mounted) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    let meTimer: ReturnType<typeof setTimeout> | undefined;
    const offChange = outbox.onChange(() => {
      void refreshPending();
      // counters in the header follow what was just sent (throttled)
      if (!meTimer) meTimer = setTimeout(() => { meTimer = undefined; void refreshMe(); }, 1500);
    });
    const offOutcome = outbox.onOutcome((o: Outcome) => {
      if (o.type === "done") {
        if (o.late) toast("ok", `${tRef.current("resultLate")}. ${tRef.current("resultLateBody")}`);
        void refreshMe();
      }
      if (o.type === "failed") {
        const id = ++toastId.current;
        setRefused((rs) => [...rs.slice(-4), { id, code: o.code, message: o.message }]);
      }
    });
    const tick = async () => {
      if (stopped) return;
      try { await outbox.flush(); } catch { /* ignore */ }
      await refreshPending();
      const due = await outbox.nextDueIn().catch(() => undefined);
      if (!stopped) timer = setTimeout(tick, due === undefined ? 15_000 : Math.max(500, Math.min(due, 15_000)));
    };
    const kick = () => { if (timer) clearTimeout(timer); void tick(); };
    const onOnline = () => { setOnline(true); void outbox.flush({ force: true }).then(refreshPending); };
    const onOffline = () => setOnline(false);
    const onVis = () => { if (document.visibilityState === "visible") kick(); };
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    document.addEventListener("visibilitychange", onVis);
    void tick();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      if (meTimer) clearTimeout(meTimer);
      offChange(); offOutcome();
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [mounted, outbox, refreshPending, refreshMe, toast]);

  // Service worker (production builds only; never caches /api or media).
  useEffect(() => {
    if (process.env.NODE_ENV !== "production" || !("serviceWorker" in navigator)) return;
    navigator.serviceWorker.register("/sw.js")
      .then(() => navigator.serviceWorker.ready)
      .then((reg) => {
        // Chunks loaded before the worker took control were not seen by it: hand them over so the
        // app shell also opens offline after the very first visit.
        const own = `${location.origin}/_next/static/`;
        const urls = performance.getEntriesByType("resource").map((e) => e.name).filter((u) => u.startsWith(own));
        reg.active?.postMessage({ type: "precache", urls });
      })
      .catch(() => { /* not fatal */ });
  }, []);

  const value: Ctx = {
    lang,
    setLang: (l) => { setLangState(l); lsSet(KEYS.lang, l); },
    t,
    workerId,
    projectId,
    signIn: (w, p) => {
      lsSet(KEYS.worker, w);
      setWorkerId(w);
      if (p) { lsSet(KEYS.project, p); setProjectId(p); }
    },
    signOut: () => { lsSet(KEYS.worker, null); setWorkerId(null); },
    outbox,
    pending,
    online,
    syncNow: async () => { await outbox.flush({ force: true }); await refreshPending(); },
    toasts,
    toast,
    dismiss,
    refused,
    dismissRefused: (id) => setRefused((rs) => rs.filter((r) => r.id !== id)),
    me,
    refreshMe,
    trialSize: me?.trial_size ?? trialCached ?? DEFAULT_TRIAL_SIZE,
  };

  return (
    <AppCtx.Provider value={value}>
      {mounted ? children : <div className="splash" aria-busy="true" />}
    </AppCtx.Provider>
  );
}
