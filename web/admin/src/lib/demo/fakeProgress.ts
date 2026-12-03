// Demo-mode GET /v1/admin/progress (docs/contracts/openapi.yaml, progress-export-examples.json): a seeded report built the
// way the server builds it (work tasks per state, approval and agreement rates, labels per UTC day zero-filled, top
// disagreements), so the Progress page has real-looking numbers with no backend. Cached for 30 s per (project_id, days).
import { TASK_STATES, type ClassDisagreement, type ProgressDay, type ProgressReport, type ProjectProgress, type VendorProgress } from "../progress";

export const PROGRESS_CACHE_MS = 30_000;
/** the demo project whose exports always fail (so the failure screen can be tried) */
export const FAIL_EXPORT_PROJECT = "00000000-0000-4000-8000-000000000004";

export interface SeedProject {
  project_id: string; name: string; vendor: string | null; status: string; schema_id: string; schema_version: number;
  assets: number; tasks: Partial<Record<string, number>>;
  agreement: { rate: number | null; pairs: number };
  /** labels on a weekday; weekends are zero, Fridays are cut by a third */
  perWeekday: number;
  dis: ClassDisagreement[]; sample: number;
}

export const PROGRESS_SEED: SeedProject[] = [
  {
    project_id: "00000000-0000-4000-8000-000000000001", name: "Pasture counts", vendor: "Demo vendor", status: "active", schema_id: "bbox", schema_version: 1,
    assets: 560, perWeekday: 52, agreement: { rate: 0.86, pairs: 96 }, sample: 13,
    tasks: { queued: 120, leased: 4, submitted: 2, in_review: 6, in_consensus: 3, disputed: 5, approved: 412, rejected: 9 },
    dis: [{ class_id: "calf", count: 13, with_classes: { cow: 13 } }, { class_id: "cow", count: 13, with_classes: { calf: 13 } }],
  },
  {
    project_id: "00000000-0000-4000-8000-000000000002", name: "Herd health tags", vendor: "Demo vendor", status: "active", schema_id: "classify", schema_version: 2,
    assets: 200, perWeekday: 20, agreement: { rate: 0.91, pairs: 40 }, sample: 9,
    tasks: { queued: 40, leased: 1, in_review: 2, disputed: 1, approved: 150, rejected: 4 },
    dis: [
      { class_id: "healthy", count: 9, with_classes: { lame: 5, thin: 4 } },
      { class_id: "lame", count: 7, with_classes: { healthy: 5, thin: 2 } },
      { class_id: "thin", count: 6, with_classes: { healthy: 4, lame: 2 } },
    ],
  },
  {
    project_id: "00000000-0000-4000-8000-000000000003", name: "Orchard counts", vendor: "Hillside team", status: "active", schema_id: "bbox", schema_version: 1,
    assets: 320, perWeekday: 31, agreement: { rate: 0.78, pairs: 58 }, sample: 12,
    tasks: { queued: 90, leased: 3, submitted: 1, in_review: 4, in_consensus: 2, disputed: 7, approved: 205, rejected: 21, cancelled: 2 },
    dis: [{ class_id: "apple", count: 8, with_classes: { pear: 8 } }, { class_id: "pear", count: 8, with_classes: { apple: 6, plum: 2 } }],
  },
  {
    // no vendor, and every export of it fails: the "No vendor" group and the failure screen
    project_id: FAIL_EXPORT_PROJECT, name: "Archive scans", vendor: null, status: "active", schema_id: "classify", schema_version: 1,
    assets: 40, perWeekday: 3, agreement: { rate: null, pairs: 0 }, sample: 0,
    tasks: { queued: 38, leased: 2 },
    dis: [],
  },
];

const round4 = (n: number) => Math.round(n * 10000) / 10000;
const sumTasks = (rows: Record<string, number>[]) => Object.fromEntries(TASK_STATES.map((s) => [s, rows.reduce((a, t) => a + (t[s] ?? 0), 0)])) as Record<string, number>;
const total = (t: Record<string, number>) => Object.values(t).reduce((a, n) => a + n, 0);
const approval = (t: Record<string, number>) => (t.approved + t.rejected > 0 ? round4(t.approved / (t.approved + t.rejected)) : null);

/** The last `days` UTC days ending at `now`, oldest first, zero-filled; a project's own rhythm (none on weekends). */
export function labelsPerDay(perWeekday: number, days: number, now: number): ProgressDay[] {
  const out: ProgressDay[] = [];
  const today = Date.UTC(new Date(now).getUTCFullYear(), new Date(now).getUTCMonth(), new Date(now).getUTCDate());
  for (let i = days - 1; i >= 0; i--) {
    const d = new Date(today - i * 86_400_000);
    const wd = d.getUTCDay(); // 0 Sunday .. 6 Saturday
    const wave = 0.7 + 0.3 * Math.sin((d.getUTCDate() % 7) + 1);
    const labels = wd === 0 || wd === 6 ? 0 : Math.round(perWeekday * wave * (wd === 5 ? 0.66 : 1));
    out.push({ day: d.toISOString().slice(0, 10), labels });
  }
  return out;
}

function projectView(p: SeedProject, days: number, now: number): ProjectProgress {
  const tasks = Object.fromEntries(TASK_STATES.map((s) => [s, p.tasks[s] ?? 0])) as Record<string, number>;
  return {
    project_id: p.project_id, name: p.name, vendor: p.vendor, status: p.status, assets: p.assets, tasks, tasks_total: total(tasks),
    approval_rate: approval(tasks), agreement_rate: p.agreement.rate, pairs_compared: p.agreement.pairs,
    labels_per_day: labelsPerDay(p.perWeekday, days, now), top_disagreements: structuredClone(p.dis), disagreement_sample: p.sample,
  };
}

function vendorView(vendor: string | null, projects: ProjectProgress[], days: number): VendorProgress {
  const tasks = sumTasks(projects.map((p) => p.tasks));
  const pairs = projects.reduce((a, p) => a + p.pairs_compared, 0);
  const agreed = projects.reduce((a, p) => a + (p.agreement_rate ?? 0) * p.pairs_compared, 0);
  const perDay: ProgressDay[] = Array.from({ length: days }, (_, i) => ({
    day: projects[0].labels_per_day[i].day, labels: projects.reduce((a, p) => a + p.labels_per_day[i].labels, 0),
  }));
  return {
    vendor, assets: projects.reduce((a, p) => a + p.assets, 0), tasks, tasks_total: total(tasks), approval_rate: approval(tasks),
    agreement_rate: pairs > 0 ? round4(agreed / pairs) : null, pairs_compared: pairs, labels_per_day: perDay, projects,
  };
}

const cache = new Map<string, number>(); // `${project_id}|${days}` -> time it was built
export function resetProgress(): void { cache.clear(); }

export function buildProgress(days: number, projectId: string | null, now = Date.now()): ProgressReport {
  const key = `${projectId ?? ""}|${days}`;
  const built = cache.get(key);
  const cached = built !== undefined && now - built < PROGRESS_CACHE_MS;
  if (!cached) cache.set(key, now);
  const seeds = PROGRESS_SEED.filter((p) => !projectId || p.project_id === projectId);
  const names = [...new Set(seeds.map((p) => p.vendor))];
  const vendors = names.map((v) => vendorView(v, seeds.filter((p) => p.vendor === v).map((p) => projectView(p, days, now)), days));
  return { generated_at: new Date(now).toISOString().replace(/\.\d{3}Z$/, "Z"), window_days: days, cached, buckets_read: 4096, vendors };
}
