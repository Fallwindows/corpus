"use client";

import { useCallback, useEffect, useRef } from "react";
import { ApiError, claim, paths, type HeldLease, type Role } from "@/lib/api";
import { prefetchAllowed, saverOn } from "@/lib/dataSaver";
import { loadBuffer, saveBuffer } from "@/lib/storage";
import { useApp } from "./AppProvider";

/** Seconds of lease a prefetched task must still have to be worth showing. */
const MIN_LEFT_MS = 20_000;

const msLeft = (l: HeldLease) => Date.parse(l.expires_at) - (Date.now() + l.clock_offset_ms);

/** Start loading a task's picture (work rendition first) so the next card opens already painted. */
export function warmImages(l: HeldLease) {
  if (typeof Image === "undefined" || l.asset.media_type !== "image") return;
  for (const u of [l.asset.thumb_url, l.asset.work_url || l.asset.media_url]) {
    if (u) { const im = new Image(); im.decoding = "async"; im.src = u; }
  }
}

/**
 * One lease queue for labeler and reviewer: `take()` hands out the next lease (a prefetched one when
 * it is still fresh, else a fresh claim) and tops the buffer up `ahead` tasks deep in the background.
 * A worker may hold at most 3 leases (behavior.md), so reviewers buffer 2 ahead (current + 2) and
 * labelers 1. The data saver switches buffering off unless the link is unmetered. Prefetch swallows
 * 204 (nothing left) and 429 (lease cap, e.g. a label task is also held); leases that expired while
 * waiting are dropped; on leave, unused leases go back with a plain release (not a skip).
 */
export function useLeasePrefetch(role: Role, ahead: number) {
  const { workerId, projectId, outbox } = useApp();
  const buf = useRef<HeldLease[]>([]);
  const filling = useRef(false);
  const alive = useRef(true);
  const loaded = useRef(false);

  const persist = useCallback(() => { if (workerId) saveBuffer(workerId, role, buf.current); }, [workerId, role]);

  // Reload: reuse what we were holding.
  useEffect(() => {
    alive.current = true;
    if (workerId && !loaded.current) {
      loaded.current = true;
      buf.current = loadBuffer(workerId, role).filter((l) => l.project_id === projectId && msLeft(l) > MIN_LEFT_MS);
      persist();
    }
    return () => {
      alive.current = false;
      // leaving the screen: hand back what we did not use (best effort; leases expire anyway)
      const spare = buf.current;
      buf.current = [];
      if (workerId) saveBuffer(workerId, role, []);
      for (const l of spare) {
        const e = outbox.create({ workerId: workerId!, kind: "release", taskRef: l.task_ref, path: paths.release(l.task_ref), body: { lease_token: l.lease_token } });
        void outbox.send(e).catch(() => {});
      }
      loaded.current = false;
    };
  }, [workerId, projectId, role, outbox, persist]);

  const topUp = useCallback(async () => {
    if (!workerId || filling.current || ahead <= 0) return;
    if (!prefetchAllowed(saverOn())) return;
    filling.current = true;
    try {
      buf.current = buf.current.filter((l) => msLeft(l) > MIN_LEFT_MS);
      while (alive.current && buf.current.length < ahead) {
        let l: HeldLease | null;
        try { l = await claim(workerId, projectId, role); } catch (e) {
          if (e instanceof ApiError) break;   // 429, 5xx, offline: quiet; the next take() claims on demand
          break;
        }
        if (!l) break;
        if (!alive.current) { // left while claiming: give it back
          const e = outbox.create({ workerId, kind: "release", taskRef: l.task_ref, path: paths.release(l.task_ref), body: { lease_token: l.lease_token } });
          void outbox.send(e).catch(() => {});
          break;
        }
        buf.current.push(l);
        warmImages(l);
        persist();
      }
    } finally {
      filling.current = false;
    }
  }, [workerId, projectId, role, ahead, outbox, persist]);

  /** The next lease, or null when nothing is left. Throws ApiError like claim(). */
  const take = useCallback(async (): Promise<HeldLease | null> => {
    if (!workerId) return null;
    while (buf.current.length) {
      const l = buf.current.shift()!;
      persist();
      if (msLeft(l) > MIN_LEFT_MS) { void topUp(); return l; }
    }
    const l = await claim(workerId, projectId, role);
    if (l) void topUp();
    return l;
  }, [workerId, projectId, role, persist, topUp]);

  /** Peek at what is waiting (for the "n more ready" hint and tests). */
  const waiting = useCallback(() => buf.current.length, []);

  return { take, topUp, waiting };
}
