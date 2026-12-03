"use client";
// The Rapid Resolve session: queue with prefetch, optimistic decisions with a 5 s undo, holds, toasts, speed check.
// All timing rules live in undoWindow.ts / speedCheck.ts / send.ts (unit-tested); this hook only wires them to React.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError } from "../api";
import { useI18n } from "../i18n";
import type { ChoiceId } from "./decisions";
import { sendWithRetry } from "./send";
import { SpeedCheck } from "./speedCheck";
import { suggestionFields } from "./suggestion";
import type { DecisionCardData, DecisionResolveBody, QueueFilter } from "./types";
import { UNDO_MS, UndoWindow, type Pending } from "./undoWindow";
import { medianSeconds } from "./view";

export interface Toast {
  id: number;
  tone: "ok" | "info" | "error";
  text: string;
  action?: { label: string; run: () => void };
}

interface Decided { card: DecisionCardData; body: DecisionResolveBody }

const FETCH_LIMIT = 20;
const LOW_WATER = 8;
const PREFETCH = 3;
const HOLD_REFRESH_MS = 45_000;
const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));
const filterKey = (f: QueueFilter) => JSON.stringify([f.order, f.project_id, f.labeler_id, f.kind, f.class_pair]);

declare global {
  interface Window { __rapidLog?: { type: string; at: number; [k: string]: unknown }[] }
}
function logEvent(type: string, extra: Record<string, unknown> = {}) {
  console.info(`[rapid] ${type}`, extra);
  try {
    (window.__rapidLog ??= []).push({ type, at: Date.now(), ...extra });
  } catch { /* no window */ }
}

export function useRapid(filter: QueueFilter) {
  const { t } = useI18n();
  const tRef = useRef(t);
  tRef.current = t;

  const [queue, setQueueState] = useState<DecisionCardData[]>([]);
  const queueRef = useRef<DecisionCardData[]>([]);
  const setQueue = useCallback((next: DecisionCardData[]) => { queueRef.current = next; setQueueState(next); }, []);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ApiError | null>(null);
  const [exhausted, setExhausted] = useState(false);
  const [done, setDone] = useState(0);
  const [times, setTimes] = useState<number[]>([]);
  const [pending, setPending] = useState<Pending<Decided>[]>([]);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [nudge, setNudge] = useState(false);
  const [lastRun, setLastRun] = useState<{ labelerId: string; name: string; count: number } | null>(null);
  const [dismissedRun, setDismissedRun] = useState<string | null>(null);
  const [sizeBase, setSizeBase] = useState<number | null>(null);

  const fetching = useRef(false);
  const exhaustedRef = useRef(false);
  const gen = useRef(0);
  const decidedRefs = useRef<string[]>([]);
  const unsent = useRef(0);
  const [since, setSince] = useState(0);
  const shownAt = useRef(0);
  const toastId = useRef(0);
  const imgCache = useRef(new Map<string, HTMLImageElement>());
  const speed = useRef(new SpeedCheck());
  const heldRefs = useRef(new Set<string>());
  const undoRef = useRef<UndoWindow<Decided> | null>(null);

  const toast = useCallback((tone: Toast["tone"], text: string, action?: Toast["action"], ms = 4500) => {
    const id = ++toastId.current;
    setToasts((x) => [...x.slice(-2), { id, tone, text, action }]);
    if (tone !== "error") setTimeout(() => setToasts((x) => x.filter((y) => y.id !== id)), ms);
    return id;
  }, []);
  const dismissToast = useCallback((id: number) => setToasts((x) => x.filter((y) => y.id !== id)), []);

  // ---- queue fetch ------------------------------------------------------------------------------------------
  const fetchMore = useCallback(async () => {
    if (fetching.current || exhaustedRef.current) return;
    fetching.current = true;
    const myGen = gen.current;
    setLoading(true);
    try {
      const exclude = [...new Set([...queueRef.current.map((c) => c.card_ref), ...decidedRefs.current.slice(-30)])].slice(-45);
      const res = await api.decisions(filter, FETCH_LIMIT, exclude);
      if (myGen !== gen.current) return;
      const have = new Set(queueRef.current.map((c) => c.card_ref));
      const fresh = res.cards.filter((c) => !have.has(c.card_ref) && !decidedRefs.current.includes(c.card_ref));
      setQueue([...queueRef.current, ...fresh]);
      // decisions in their undo window or on the wire are still open on the server: do not count them as left
      setSizeBase(Math.max(0, res.queue_size - unsent.current - (undoRef.current?.pending().length ?? 0)));
      setSince(0);
      if (fresh.length === 0) { exhaustedRef.current = true; setExhausted(true); }
      setError(null);
    } catch (e) {
      if (myGen !== gen.current) return;
      setError(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e)));
    } finally {
      if (myGen === gen.current) { fetching.current = false; setLoading(false); }
    }
    // filter identity is tracked by filterKey below
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterKey(filter), setQueue]);

  const reload = useCallback(() => {
    gen.current++;
    fetching.current = false;
    exhaustedRef.current = false;
    setExhausted(false);
    setQueue([]);
    setError(null);
    void fetchMore();
  }, [fetchMore, setQueue]);

  // a new filter or order starts a fresh queue (decisions already made keep their own windows)
  const first = useRef(true);
  useEffect(() => {
    if (first.current) { first.current = false; }
    reload();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterKey(filter)]);

  // keep a few cards ahead
  useEffect(() => {
    if (queue.length < LOW_WATER && !exhausted && !loading && !error) void fetchMore();
  }, [queue.length, exhausted, loading, error, fetchMore]);

  // ---- prefetch images for the next cards -------------------------------------------------------------------
  useEffect(() => {
    for (const c of queue.slice(0, PREFETCH + 1)) {
      const url = c.asset.image_url;
      if (!url || imgCache.current.has(url)) continue;
      const img = new Image();
      img.src = url;
      void img.decode?.().catch(() => {});
      imgCache.current.set(url, img);
    }
    if (imgCache.current.size > 40) {
      const keep = new Set(queue.map((c) => c.asset.image_url));
      for (const k of imgCache.current.keys()) if (!keep.has(k)) imgCache.current.delete(k);
    }
  }, [queue]);

  // ---- hold the card in front of the admin (best effort) ----------------------------------------------------
  const currentRef = queue[0]?.card_ref;
  useEffect(() => {
    if (!currentRef) return;
    shownAt.current = performance.now();
    let cancelled = false;
    const hold = () =>
      api.hold(currentRef).then(
        (r) => {
          if (cancelled || r.held || !r.held_by || r.skipped) return;
          // another admin opened it first: leave it to them (a later top-up brings it back if their hold lapses)
          if (queueRef.current[0]?.card_ref === currentRef && queueRef.current.length > 1) setQueue(queueRef.current.slice(1));
          if (!heldRefs.current.has(currentRef)) { heldRefs.current.add(currentRef); toast("info", tRef.current("rr.toast.held")); }
        },
        () => { /* best effort */ },
      );
    void hold();
    const iv = setInterval(hold, HOLD_REFRESH_MS);
    return () => { cancelled = true; clearInterval(iv); };
  }, [currentRef, toast, setQueue]);

  // ---- sending decisions -------------------------------------------------------------------------------------
  const sendPending = useCallback(async (p: Pending<Decided>, flushed: boolean) => {
    const { card, body } = p.payload;
    unsent.current += 1;
    const out = await sendWithRetry(() => api.resolveCard(card.card_ref, body, p.key, flushed), sleep);
    unsent.current = Math.max(0, unsent.current - 1);
    const tr = tRef.current;
    switch (out.kind) {
      case "ok": return;
      case "already_resolved": toast("info", tr("rr.toast.already")); return;
      case "forbidden": toast("info", tr("rr.toast.own"), undefined, 6500); return;
      case "conflict": toast("error", tr("rr.toast.error", { msg: out.message })); return;
      case "error": toast("error", tr("rr.toast.error", { msg: `${out.status} ${out.code}` })); return;
      case "unavailable":
        // keep the decision and its key: Try again re-sends the very same request
        toast("error", tr("rr.toast.unavailable"), { label: tr("rr.toast.retry"), run: () => void sendPending(p, false) });
    }
  }, [toast]);

  if (!undoRef.current) {
    undoRef.current = new UndoWindow<Decided>({ send: (p, flushed) => void sendPending(p, flushed), onChange: setPending, windowMs: UNDO_MS });
  }
  const undoWin = undoRef.current;
  // keep the latest sendPending without recreating the window
  useEffect(() => {
    const onHide = () => undoWin.flush();
    window.addEventListener("pagehide", onHide);
    return () => { window.removeEventListener("pagehide", onHide); undoWin.flush(); };
  }, [undoWin]);

  // ---- actions -----------------------------------------------------------------------------------------------
  /** Returns "sent" once the decision is taken, "need_note" when the choice requires one, or null (nothing to decide). */
  const choose = useCallback((id: ChoiceId, opts: { reasons?: string[]; note?: string } = {}): "taken" | "need_note" | null => {
    const card = queueRef.current[0];
    if (!card) return null;
    const def = card.choices.find((c) => c.id === id);
    if (!def) return null;
    const note = (opts.note ?? "").trim();
    if (def.requires_note && !note) return "need_note";
    const ms = Math.max(0, Math.round(performance.now() - shownAt.current));
    const sug = suggestionFields(card, id);
    const body: DecisionResolveBody = {
      choice: id, reasons: opts.reasons ?? [], note: note || null, decision_ms: ms, mode: "rapid",
      suggestion_shown: sug.shown, suggestion_accepted: sug.accepted, ...(card.audit ? { audit: true } : {}),
    };
    undoWin.push({ card, body });
    decidedRefs.current.push(card.card_ref);
    setQueue(queueRef.current.slice(1));
    setDone((n) => n + 1);
    setTimes((x) => [...x, ms]);
    setSince((n) => n + 1);
    const w = card.labels[0]?.worker;
    setLastRun((r) => (w ? (r && r.labelerId === w.worker_id ? { ...r, count: r.count + 1 } : { labelerId: w.worker_id, name: w.display_name, count: 1 }) : r));
    if (speed.current.record(ms)) {
      setNudge(true);
      logEvent("speed-check", { run: 10, decision_ms: ms });
    }
    return "taken";
  }, [setQueue, undoWin]);

  const skip = useCallback(() => {
    const q = queueRef.current;
    if (q.length < 2) return;
    setQueue([...q.slice(1), q[0]]);
  }, [setQueue]);

  const undo = useCallback(() => {
    const p = undoWin.undo();
    const tr = tRef.current;
    if (!p) {
      toast("info", tr("rr.toast.tooLate"));
      return;
    }
    const { card } = p.payload;
    decidedRefs.current = decidedRefs.current.filter((r) => r !== card.card_ref);
    setQueue([card, ...queueRef.current.filter((c) => c.card_ref !== card.card_ref)]);
    setDone((n) => Math.max(0, n - 1));
    setTimes((x) => x.slice(0, -1));
    setSince((n) => Math.max(0, n - 1));
    speed.current.reset();
    toast("info", tr("rr.toast.undone"), undefined, 2500);
  }, [setQueue, toast, undoWin]);

  const current = queue[0] ?? null;
  const remaining = exhausted && queue.length === 0 ? 0 : sizeBase === null ? queue.length : Math.max(queue.length, sizeBase - since);
  const total = done + remaining;
  const runEnd = useMemo(() => {
    if (filter.order !== "labeler" || !lastRun || dismissedRun === `${lastRun.labelerId}:${lastRun.count}`) return null;
    const cur = current?.labels[0]?.worker?.worker_id;
    return cur === lastRun.labelerId ? null : lastRun;
  }, [filter.order, lastRun, dismissedRun, current]);

  return {
    current, upcoming: queue.slice(1, 1 + PREFETCH), loading, error, exhausted,
    empty: !current && exhausted && pending.length === 0,
    done, medianS: medianSeconds(times), remaining, progress: total > 0 ? done / total : 0,
    pending, latest: pending.length ? pending[pending.length - 1] : null,
    toasts, dismissToast, toast, nudge, dismissNudge: () => setNudge(false),
    runEnd, dismissRunEnd: () => lastRun && setDismissedRun(`${lastRun.labelerId}:${lastRun.count}`),
    choose, skip, undo, reload,
  };
}
