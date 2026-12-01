import type { DisputeView } from "./api";

export const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export function shortId(id: string | null | undefined): string {
  if (!id) return "—";
  return id.length > 13 ? `${id.slice(0, 8)}…${id.slice(-4)}` : id;
}

/** "3d 4h", "5h 12m", "42s" — compact age from an ISO timestamp. */
export function formatAge(iso: string, now = Date.now()): string {
  const s = Math.max(0, Math.floor((now - Date.parse(iso)) / 1000));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m`;
  return `${Math.floor(h / 24)}d ${h % 24}h`;
}

export function countBy<T, K extends string>(rows: T[], key: (r: T) => K): Partial<Record<K, number>> {
  const out: Partial<Record<K, number>> = {};
  for (const r of rows) out[key(r)] = (out[key(r)] ?? 0) + 1;
  return out;
}

export function oldestFirst(rows: DisputeView[]): DisputeView[] {
  return [...rows].sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at));
}

export type SortDir = "asc" | "desc";

export function compareValues(a: string | number | boolean | null, b: string | number | boolean | null): number {
  if (a === b) return 0;
  if (a === null) return 1; // nulls last
  if (b === null) return -1;
  if (typeof a === "number" && typeof b === "number") return a - b;
  if (typeof a === "boolean" && typeof b === "boolean") return Number(a) - Number(b);
  return String(a).localeCompare(String(b), undefined, { numeric: true });
}

export function sortRows<T>(
  rows: T[],
  get: (r: T) => string | number | boolean | null,
  dir: SortDir,
): T[] {
  const m = dir === "asc" ? 1 : -1;
  // stable: Array.prototype.sort is stable in modern engines
  return [...rows].sort((x, y) => m * compareValues(get(x), get(y)));
}

const MANUAL_KEY = "corpus.admin.manualWorkers";

export function loadManualWorkers(): string[] {
  try {
    const v = JSON.parse(window.localStorage.getItem(MANUAL_KEY) || "[]");
    return Array.isArray(v) ? v.filter((x) => typeof x === "string" && UUID_RE.test(x)) : [];
  } catch {
    return [];
  }
}

export function saveManualWorkers(ids: string[]): void {
  try {
    window.localStorage.setItem(MANUAL_KEY, JSON.stringify(ids));
  } catch {
    /* ignore */
  }
}
