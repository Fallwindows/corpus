"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { sendEntry } from "@/lib/api";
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
}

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
  const toastId = useRef(0);
  const outbox = useMemo(() => new Outbox(makeStore(), sendEntry), []);

  const langRef = useRef<Lang>("en");
  langRef.current = lang;
  const t = useCallback((k: MsgKey, vars?: Record<string, string | number>) => format(messages[lang][k], vars), [lang]);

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

  const refreshPending = useCallback(async () => {
    try { setPending((await outbox.pending(workerId ?? undefined)).length); } catch { /* ignore */ }
  }, [outbox, workerId]);

  // Background sync loop: flush on online / visibility / timer. Never gated on navigator.onLine
  // (it lies on captive portals and weak signal) — we just attempt and back off.
  useEffect(() => {
    if (!mounted) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    const offChange = outbox.onChange(() => { void refreshPending(); });
    const offOutcome = outbox.onOutcome((o: Outcome) => {
      const m = messages[langRef.current];
      if (o.type === "failed") toast("error", `${m.syncFailed} (${o.code}).`);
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
      offChange(); offOutcome();
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
      document.removeEventListener("visibilitychange", onVis);
    };
  }, [mounted, outbox, refreshPending, toast]);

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
  };

  return (
    <AppCtx.Provider value={value}>
      {mounted ? children : <div className="splash" aria-busy="true" />}
    </AppCtx.Provider>
  );
}
