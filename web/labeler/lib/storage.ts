/** Small, failure-tolerant localStorage helpers (private mode / blocked storage must not crash). */
import type { HeldLease, Role } from "./api";

export function lsGet(key: string): string | null {
  try { return globalThis.localStorage?.getItem(key) ?? null; } catch { return null; }
}
export function lsSet(key: string, v: string | null) {
  try {
    if (v === null) globalThis.localStorage?.removeItem(key);
    else globalThis.localStorage?.setItem(key, v);
  } catch { /* ignore */ }
}

export const KEYS = {
  worker: "corpus.workerId",
  project: "corpus.projectId",
  lang: "corpus.lang",
  held: (worker: string, role: Role) => `corpus.held.${worker}.${role}`,
  /** ISO time the worker finished the onboarding flow on this device. */
  onboarded: (worker: string) => `corpus.onboarded.${worker}`,
  /** last trial_size /me told us, so the progress still reads right offline */
  trialSize: (worker: string) => `corpus.trialSize.${worker}`,
};

/** The task currently open on this device, plus the unsent draft, so a reload resumes it. */
export interface HeldTask<D = unknown> {
  lease: HeldLease;
  draft: D | null;
}

export function loadHeld<D>(worker: string, role: Role): HeldTask<D> | null {
  const raw = lsGet(KEYS.held(worker, role));
  if (!raw) return null;
  try { return JSON.parse(raw) as HeldTask<D>; } catch { return null; }
}

export function saveHeld<D>(worker: string, role: Role, h: HeldTask<D> | null) {
  lsSet(KEYS.held(worker, role), h ? JSON.stringify(h) : null);
}

export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Leases fetched ahead of time (prefetch buffer), kept so a reload reuses them instead of stranding them. */
const bufKey = (worker: string, role: Role) => `corpus.buffer.${worker}.${role}`;
export function loadBuffer(worker: string, role: Role): HeldLease[] {
  const raw = lsGet(bufKey(worker, role));
  if (!raw) return [];
  try { const v = JSON.parse(raw); return Array.isArray(v) ? (v as HeldLease[]) : []; } catch { return []; }
}
export function saveBuffer(worker: string, role: Role, leases: HeldLease[]) {
  lsSet(bufKey(worker, role), leases.length ? JSON.stringify(leases) : null);
}
