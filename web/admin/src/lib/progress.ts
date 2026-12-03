// Progress report: types (corpus/contracts/interfaces.py "progress and export", docs/contracts/progress-export-examples.json)
// and the pure view-model helpers the page uses. No React here, so it is unit-tested (progress.test.ts).

export const TASK_STATES = [
  "queued", "leased", "submitted", "in_review", "in_consensus", "disputed", "approved", "rejected", "recheck_pending", "cancelled",
] as const;
export type TaskState = (typeof TASK_STATES)[number];

export interface ProgressDay { day: string; labels: number }
export interface ClassDisagreement { class_id: string; count: number; with_classes: Record<string, number> }

export interface ProjectProgress {
  project_id: string;
  name: string;
  vendor: string | null;
  status: string;
  assets: number;
  tasks: Record<string, number>;
  tasks_total: number;
  approval_rate: number | null;
  agreement_rate: number | null;
  pairs_compared: number;
  labels_per_day: ProgressDay[];
  top_disagreements: ClassDisagreement[];
  disagreement_sample: number;
}

export interface VendorProgress {
  vendor: string | null;
  assets: number;
  tasks: Record<string, number>;
  tasks_total: number;
  approval_rate: number | null;
  agreement_rate: number | null;
  pairs_compared: number;
  labels_per_day: ProgressDay[];
  projects: ProjectProgress[];
}

export interface ProgressReport {
  generated_at: string;
  window_days: number;
  cached: boolean;
  buckets_read: number;
  vendors: VendorProgress[];
}

export const DAY_CHOICES = [7, 14, 30] as const;
export const DEFAULT_DAYS = 14;
export const REFRESH_MS = 30_000;

/** "97.7%"; null is an em dash (the caller adds the words). */
export function rateText(r: number | null | undefined): string {
  return r == null ? "—" : `${(r * 100).toFixed(1)}%`;
}

/** Vendors A-Z, the "no vendor" group last. The server sends them in its own order; the page does not rely on it. */
export function orderVendors(vendors: VendorProgress[]): VendorProgress[] {
  return [...vendors].sort((a, b) => {
    if ((a.vendor === null) !== (b.vendor === null)) return a.vendor === null ? 1 : -1;
    return (a.vendor ?? "").localeCompare(b.vendor ?? "");
  });
}

/** Tasks per state in the contract's order, zero-count states dropped; every state is listed in the table view. */
export function stateRows(tasks: Record<string, number>, all = false): { state: TaskState; count: number }[] {
  const rows = TASK_STATES.map((s) => ({ state: s, count: tasks[s] ?? 0 }));
  return all ? rows : rows.filter((r) => r.count > 0);
}

/** A "nice" top for a bar axis: 1, 2, 5 times a power of ten that is at least `max` (min 1 so an all-zero chart still has a scale). */
export function niceMax(max: number): number {
  if (!(max > 0)) return 1;
  const pow = 10 ** Math.floor(Math.log10(max));
  for (const m of [1, 2, 5, 10]) if (m * pow >= max) return m * pow;
  return 10 * pow;
}

export interface Bar { x: number; y: number; w: number; h: number; value: number; label: string }

/** Bars for a column chart in a `width` x `height` box: equal slots, height scaled to the nice axis top. Zero is a zero-height bar. */
export function columnBars(days: ProgressDay[], width: number, height: number): { bars: Bar[]; top: number } {
  const top = niceMax(Math.max(0, ...days.map((d) => d.labels)));
  const slot = days.length ? width / days.length : width;
  const gap = Math.min(4, slot * 0.2);
  const bars = days.map((d, i) => {
    const h = Math.round((d.labels / top) * height * 100) / 100;
    return { x: Math.round((i * slot + gap / 2) * 100) / 100, y: Math.round((height - h) * 100) / 100, w: Math.max(1, Math.round((slot - gap) * 100) / 100), h, value: d.labels, label: d.day };
  });
  return { bars, top };
}

/** Share of `max` as a whole percent 0..100 for a CSS bar (a non-zero value is at least 2% so it stays visible). */
export function barPct(value: number, max: number): number {
  if (!(max > 0) || !(value > 0)) return 0;
  return Math.max(2, Math.min(100, Math.round((value / max) * 100)));
}

export function totalLabels(days: ProgressDay[]): number {
  return days.reduce((a, d) => a + d.labels, 0);
}

/** "May 3" style day for axis text, from a UTC YYYY-MM-DD (never shifts by the viewer's time zone). */
export function dayLabel(day: string, lang: string): string {
  const d = new Date(`${day}T00:00:00Z`);
  if (Number.isNaN(d.getTime())) return day;
  return new Intl.DateTimeFormat(lang, { month: "short", day: "numeric", timeZone: "UTC" }).format(d);
}

/** The other classes a class is confused with, most often first: "cow 11, bull 3". */
export function withClassesText(w: Record<string, number>): string {
  return Object.entries(w).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0])).map(([k, n]) => `${k} ${n}`).join(", ");
}

export function hasWork(p: { tasks_total: number; assets: number }): boolean {
  return p.tasks_total > 0 || p.assets > 0;
}
