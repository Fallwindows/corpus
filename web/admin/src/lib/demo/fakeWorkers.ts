// Demo-mode worker administration (docs/contracts/openapi.yaml: /v1/admin/workers, .../history, .../status).
// Same rules as the real service (decisions.md #68-#71): allowed actions per status, expected_status_version (409),
// one active saga per kind (409), NOT_ENOUGH_GOLD on a trial_failed reinstate, own worker id (403), idempotent replay.
import { REVIEWERS } from "./fakeFarm";
import type {
  HistoryEntry, ReviewerSummary, SagaSummary, WorkerAction, WorkerDetail, WorkerListItem, RecentLabel, Country,
} from "../workers";
import type { WorkerStatus } from "../api";

export interface FW {
  worker_id: string; status: WorkerStatus; status_version: number; flagged: boolean;
  trial_passes: number; checks_passed: number; checks_failed: number;
  display_name: string; country: Country; created_at: string; timezone: string | null;
  reviewer: ReviewerSummary | null; sagas: (SagaSummary & { startMs: number; doneLogged?: boolean })[];
  history: HistoryEntry[]; recent: RecentLabel[]; labels_total: number; labels_7d: number;
  /** gold assets this worker has not seen yet (a trial_failed reinstate needs trial_size of them) */
  gold_left: number;
}

const TRIAL_SIZE = 20;
const FIRST = ["Diego C.", "Marta P.", "Ana M.", "Luis R.", "Pedro G.", "Rosa T.", "Sofia L.", "Rosa V."];
const MORE: [string, Country][] = [
  ["Camila H.", "CO"], ["Jorge B.", "MX"], ["Tom W.", "US"], ["Valeria O.", "CO"], ["Mateo S.", "MX"], ["Hannah K.", "US"],
  ["Andres F.", "CO"], ["Lucia D.", "MX"], ["Ben A.", "US"], ["Paula N.", "CO"], ["Ivan Z.", "MX"], ["Grace E.", "US"],
  ["Santiago M.", "CO"], ["Elena R.", "MX"], ["Jack T.", "US"], ["Nora P.", "OTHER"], ["Omar Q.", "OTHER"],
];
const COUNTRY8: Country[] = ["MX", "MX", "CO", "US", "CO", "MX", "US", "CO"];
const TZ: Record<Country, string> = { US: "America/Chicago", MX: "America/Mexico_City", CO: "America/Bogota", OTHER: "UTC" };

const iso = (ms: number) => new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");
function uuidInt(n: number): string {
  const h = n.toString(16).padStart(32, "0");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}
function rng(seed: number) { let x = seed || 1; return () => ((x = (Math.imul(x, 1103515245) + 12345) >>> 0) / 4294967296); }

/** Status a worker's timeline has to reach, in order, for a given final status. */
const PATH: Record<WorkerStatus, WorkerStatus[]> = {
  trial: [], trial_failed: [], standard: ["standard"], probation: ["standard", "probation"], flagged: ["standard", "flagged"],
  reviewer: ["standard", "reviewer"], cut_off: ["standard", "probation", "cut_off"],
};

export function buildWorker(i: number, id: string, status: WorkerStatus, flagged: boolean, tp: number, ok: number, bad: number, name: string, country: Country, now: number): FW {
  const r = rng(i * 7919 + 13);
  const created = now - (60 - i * 2) * 86_400_000;
  const w: FW = {
    worker_id: id, status, status_version: 1 + PATH[status].length + (status === "trial_failed" ? 1 : 0), flagged, trial_passes: tp,
    checks_passed: ok, checks_failed: bad, display_name: name, country, created_at: iso(created), timezone: TZ[country], reviewer: null, sagas: [],
    history: [], recent: [], labels_total: tp + ok + bad + Math.floor(r() * 200), labels_7d: Math.floor(r() * 150),
    gold_left: status === "trial_failed" ? (i % 2 === 0 ? 14 : 60) : 80,
  };
  const h: HistoryEntry[] = [];
  let t = created + 86_400_000;
  let n = 0;
  const e = (p: Partial<HistoryEntry> & { kind: string }): void => { h.push({ entry_id: `e${i}-${n++}`, at: iso(t), detail: {}, ...p }); };
  if (status === "trial_failed") { t += 3_600_000; e({ kind: "gold_fail", reason: "gold_failed" }); t += 60_000; e({ kind: "status_change", from_status: "trial", to_status: "trial_failed", reason: "trial_failed", detail: { status_version: 2 } }); }
  else if (status !== "trial") { e({ kind: "status_change", from_status: "trial", to_status: "standard", reason: "trial_passed", detail: { status_version: 2 } }); }
  let prev: WorkerStatus = "standard";
  for (const to of PATH[status].slice(1)) {
    t += 5 * 86_400_000;
    const admin = to === "cut_off" || (to === "probation" && i % 3 === 0) || (to === "reviewer" && i % 2 === 1);
    if (admin) {
      const action: WorkerAction = to === "cut_off" ? "cut_off" : to === "probation" ? "probation" : "promote";
      const note = to === "cut_off" ? "Boxes on the wrong animals in three batches; confirmed by the recheck" : to === "probation" ? "Three boxes on cows only in the last batch" : "Strong review calls for two weeks";
      e({ kind: "admin_override", action, admin_id: "00000000-0000-4000-8000-0000000000ad", note, from_status: prev, to_status: to, reason: "admin_override", detail: { status_version: h.length + 2 } });
    } else {
      e({ kind: "status_change", from_status: prev, to_status: to, reason: to === "reviewer" ? "promotion" : "check_failed", detail: { status_version: h.length + 2 } });
    }
    if (to === "probation" || to === "cut_off") {
      const kind = to === "probation" ? "probation_recheck" : "cutoff_recheck";
      const sid = uuidInt(0x5a6a0000 + i * 10 + (to === "cut_off" ? 1 : 0));
      const queued = 18 + (i % 9) * 3;
      w.sagas.unshift({ saga_id: sid, kind, state: "done", queued, passed: queued - 2, failed: 2, created_at: iso(t), updated_at: iso(t + 3_600_000), startMs: t, doneLogged: true });
      e({ kind: "saga_started", saga_id: sid, saga_kind: kind, saga_state: "running" });
    }
    prev = to;
  }
  // scattered checks over the last weeks
  const total = Math.min(ok + bad, 40);
  const checks: HistoryEntry[] = [];
  for (let k = 0; k < total; k++) {
    const failed = k % Math.max(2, Math.round((ok + bad) / Math.max(1, bad))) === 0 && bad > 0;
    const at = now - (total - k) * 5 * 3_600_000;
    checks.push({ entry_id: `c${i}-${k}`, at: iso(at), kind: failed ? "check_fail" : "check_pass", reason: failed ? "review_rejected" : undefined, task_ref: `t${(0x1a30 + i).toString(16)}${k.toString(16).padStart(32, "0")}`, detail: {} });
  }
  w.history = [...h, ...checks].sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
  const outcomes: RecentLabel["outcome"][] = ["approved", "approved", "submitted", "corrected", "approved", "rejected"];
  w.recent = Array.from({ length: Math.min(20, w.labels_total) }, (_, k) => ({
    task_ref: `t${(0x2b40 + i).toString(16)}${k.toString(16).padStart(32, "0")}`, label_id: uuidInt(0x1abe1000 + i * 100 + k),
    created_at: iso(now - (k + 1) * 47 * 60_000), outcome: outcomes[(k + i) % outcomes.length],
  }));
  return w;
}

/** The seed: the 8 workers the dispute queue knows, the 3 reviewers it grades, and 14 more (25 in all). */
export function seedWorkers(base: [WorkerStatus, boolean, number, number, number][], now: number): FW[] {
  const out: FW[] = [];
  base.forEach(([st, fl, tp, ok, bad], i) => out.push(buildWorker(i, uuidInt(0xa11ce000 + i), st, fl, tp, ok, bad, FIRST[i], COUNTRY8[i], now)));
  const rates = [0.88, 0.8125, 0.78], calls = [140, 100, 60];
  REVIEWERS.forEach((rv, k) => {
    const w = buildWorker(8 + k, rv.id, "reviewer", false, 100, 400 + k * 80, 3 + k, rv.name.replace("Reviewer ", ""), (["US", "MX", "CO"] as Country[])[k], now);
    const c = calls[k];
    w.reviewer = { calls: c, upheld: Math.round(rates[k] * c), overturned: c - Math.round(rates[k] * c), upheld_rate: rates[k], last100_calls: Math.min(100, c), last100_upheld_rate: rates[k], below_threshold: rates[k] < 0.85 && c >= 20 };
    out.push(w);
  });
  const extra: [WorkerStatus, boolean, number, number, number][] = [
    ["standard", false, 20, 61, 1], ["standard", false, 20, 140, 4], ["trial", false, 9, 0, 0], ["standard", false, 20, 33, 0], ["trial", false, 14, 0, 0],
    ["standard", true, 20, 90, 7], ["probation", false, 20, 55, 4], ["trial_failed", false, 6, 0, 1], ["standard", false, 20, 210, 5], ["cut_off", true, 20, 48, 11],
    ["trial_failed", false, 7, 0, 1], ["standard", false, 20, 18, 0], ["trial", false, 3, 0, 0], ["flagged", true, 20, 120, 9],
  ];
  extra.forEach(([st, fl, tp, ok, bad], k) => {
    const [name, country] = MORE[k];
    out.push(buildWorker(11 + k, uuidInt(0xa11ce100 + k), st, fl, tp, ok, bad, name, country, now));
  });
  // one probation worker with a recheck still running (progress moves while you watch)
  const run = out.find((w) => w.status === "probation" && w.worker_id.endsWith("0100") === false && w.sagas.length === 0) ?? out.find((w) => w.status === "probation")!;
  const q = 30;
  run.sagas.unshift({ saga_id: uuidInt(0x5a6a9999), kind: "probation_recheck", state: "waiting_results", queued: q, passed: 9, failed: 1, created_at: iso(now - 30_000), updated_at: iso(now), startMs: now - 30_000, doneLogged: false });
  return out;
}


// ---- saga clock: a running recheck advances with time (about 1 label per 3 s) ----
function tickSagas(w: FW, now: number): void {
  for (const s of w.sagas) {
    if (s.state === "done" || s.state === "failed") continue;
    const base = s.startMs === 0 ? now : s.startMs;
    const advanced = Math.floor((now - base) / 3000);
    const done = Math.min(s.queued, Math.max(s.passed + s.failed, advanced));
    s.failed = Math.min(done, Math.max(s.failed, Math.floor(done / 9)));
    s.passed = done - s.failed;
    s.updated_at = iso(now);
    s.state = done >= s.queued ? "done" : done > 0 ? "waiting_results" : "running";
    if (s.state === "done" && !s.doneLogged) {
      s.doneLogged = true;
      w.history.unshift({ entry_id: `sd-${s.saga_id}`, at: iso(now), kind: "saga_done", saga_id: s.saga_id, saga_kind: s.kind, saga_state: "done", detail: { passed: s.passed, failed: s.failed } });
    }
  }
}
const activeSaga = (w: FW, kind: SagaSummary["kind"]) => w.sagas.find((s) => s.kind === kind && s.state !== "done" && s.state !== "failed");

export function allowedActions(w: FW): WorkerAction[] {
  switch (w.status) {
    case "trial": return ["cut_off"];
    case "trial_failed": return ["reinstate", "cut_off"];
    case "standard": return ["probation", "cut_off", "promote"];
    case "flagged": return ["probation", "cut_off", "promote", "reinstate"];
    case "reviewer": return ["probation", "cut_off", "demote"];
    case "probation": return ["cut_off"];
    case "cut_off": return ["reinstate"];
  }
}

function sagaView(s: FW["sagas"][number]): SagaSummary {
  return { saga_id: s.saga_id, kind: s.kind, state: s.state, queued: s.queued, passed: s.passed, failed: s.failed, created_at: s.created_at, updated_at: s.updated_at };
}
export function listItem(w: FW, now: number): WorkerListItem {
  tickSagas(w, now);
  const total = w.checks_passed + w.checks_failed;
  const active = w.sagas.find((s) => s.state !== "done" && s.state !== "failed");
  return {
    worker_id: w.worker_id, display_name: w.display_name, country: w.country, status: w.status, status_version: w.status_version, flagged: w.flagged,
    trial_passes: w.trial_passes, checks_passed: w.checks_passed, checks_failed: w.checks_failed,
    fail_rate: total ? Math.round((w.checks_failed / total) * 10000) / 10000 : null, created_at: w.created_at,
    reviewer: w.reviewer, saga: active ? sagaView(active) : null,
  };
}
export function detail(w: FW, now: number, openDisputes: number): WorkerDetail {
  const li = listItem(w, now);
  return {
    ...li, timezone: w.timezone, updated_at: iso(now), trial_size: TRIAL_SIZE, gold_project_id: "00000000-0000-4000-8000-000000000002",
    checks_total: li.checks_passed + li.checks_failed, labels_total: w.labels_total, labels_7d: w.labels_7d, open_disputes: openDisputes,
    sagas: w.sagas.slice(0, 5).map(sagaView), recent_labels: w.recent.slice(0, 20),
    recent_facts: w.history.filter((e) => !e.kind.startsWith("saga_")).slice(0, 10), allowed_actions: allowedActions(w),
  };
}

type Err = { status: number; code: string; message: string };
export function listWorkers(ws: Iterable<FW>, q: URLSearchParams, now: number): { ok: true; body: unknown } | { ok: false; err: Err } {
  const status = q.get("status"), country = q.get("country"), flagged = q.get("flagged"), text = (q.get("q") ?? "").trim().toLowerCase();
  if (status && !["trial", "trial_failed", "standard", "probation", "flagged", "reviewer", "cut_off"].includes(status)) return { ok: false, err: { status: 422, code: "INVALID_PAYLOAD", message: "status is not a worker status" } };
  if (country && !["US", "MX", "CO", "OTHER"].includes(country)) return { ok: false, err: { status: 422, code: "INVALID_PAYLOAD", message: "country must be US, MX, CO or OTHER" } };
  const limit = Math.min(200, Math.max(1, Number(q.get("limit") ?? 50) || 50));
  let rows = [...ws].filter((w) => (!status || w.status === status) && (!country || w.country === country)
    && (flagged === null || (flagged === "true") === w.flagged)
    && (!text || w.worker_id === text || w.display_name.toLowerCase().includes(text)));
  rows.sort((a, b) => b.created_at.localeCompare(a.created_at) || b.worker_id.localeCompare(a.worker_id));
  const cur = q.get("cursor");
  if (cur) {
    let key: string;
    try { key = atob(cur); } catch { return { ok: false, err: { status: 422, code: "INVALID_PAYLOAD", message: "bad cursor" } }; }
    const [at, id] = key.split("|");
    rows = rows.filter((w) => w.created_at < at || (w.created_at === at && w.worker_id < id));
  }
  const page = rows.slice(0, limit);
  const last = page[page.length - 1];
  return { ok: true, body: { items: page.map((w) => listItem(w, now)), next_cursor: rows.length > limit && last ? btoa(`${last.created_at}|${last.worker_id}`) : null } };
}

export function historyPage(w: FW, q: URLSearchParams, now: number): { ok: true; body: unknown } | { ok: false; err: Err } {
  tickSagas(w, now);
  const limit = Math.min(200, Math.max(1, Number(q.get("limit") ?? 50) || 50));
  let off = 0;
  const cur = q.get("cursor");
  if (cur) {
    off = Number(atob(cur).replace("o:", ""));
    if (!Number.isInteger(off) || off < 0) return { ok: false, err: { status: 422, code: "INVALID_PAYLOAD", message: "bad cursor" } };
  }
  const items = w.history.slice(off, off + limit);
  return { ok: true, body: { items, next_cursor: off + limit < w.history.length ? btoa(`o:${off + limit}`) : null } };
}

const STATUS_LABEL: Record<WorkerStatus, string> = { trial: "trial", trial_failed: "trial failed", standard: "standard", probation: "probation", flagged: "flagged", reviewer: "reviewer", cut_off: "cut off" };

/** Apply one admin action. Returns the contract's WorkerActionResult or the refusal. */
export function applyAction(
  w: FW, admin: string, body: { action?: unknown; expected_status_version?: unknown; note?: unknown; clear_flag?: unknown }, now: number,
): { ok: true; result: unknown } | { ok: false; err: Err } {
  const bad = (m: string) => ({ ok: false as const, err: { status: 422, code: "INVALID_PAYLOAD", message: m } });
  const refuse = (code: string, message: string, status = 409) => ({ ok: false as const, err: { status, code, message } });
  const a = body.action as WorkerAction;
  if (!["probation", "cut_off", "reinstate", "promote", "demote"].includes(String(a))) return bad("body.action: Input should be 'probation', 'cut_off', 'reinstate', 'promote' or 'demote'");
  if (!Number.isInteger(body.expected_status_version)) return bad("body.expected_status_version: Field required");
  if (typeof body.note !== "string" || body.note.trim().length < 1 || body.note.length > 2000) return bad("body.note: String should have at least 1 character");
  if (w.worker_id === admin) return refuse("WORKER_NOT_ALLOWED", "an admin cannot change the status of their own worker id", 403);
  if (body.expected_status_version !== w.status_version) return refuse("INVALID_STATE", `worker status_version is ${w.status_version}, not ${body.expected_status_version} (changed meanwhile)`);
  if (!allowedActions(w).includes(a)) return refuse("INVALID_STATE", `${a} is not allowed for a ${STATUS_LABEL[w.status]} worker`);
  const from = w.status;
  const sagaKind: SagaSummary["kind"] | null = a === "probation" ? "probation_recheck" : a === "cut_off" ? "cutoff_recheck" : null;
  if (sagaKind && activeSaga(w, sagaKind)) return refuse("INVALID_STATE", `a ${sagaKind} saga is already active for this worker`);
  let message = "";
  let saga: SagaSummary | null = null;
  const name = w.display_name;
  if (a === "reinstate" && from === "trial_failed" && w.gold_left < TRIAL_SIZE) {
    return refuse("NOT_ENOUGH_GOLD", `reinstate needs ${TRIAL_SIZE} unseen gold assets for this worker in project Herd health tags; only ${w.gold_left} are left. Upload more gold first.`);
  }
  let to: WorkerStatus;
  switch (a) {
    case "probation": to = "probation"; message = `${name} is on probation: all of their past work is being rechecked and every new label is reviewed.`; break;
    case "cut_off": to = "cut_off"; message = `${name} is cut off: no new work, and all of their past work is queued for recheck.`; break;
    case "promote": to = "reviewer"; message = `${name} is now a reviewer (promotion thresholds skipped).`; break;
    case "demote": to = "standard"; w.flagged = true; message = `${name} is back to standard and flagged, so they are not promoted again automatically.`; break;
    case "reinstate":
      if (from === "trial_failed") { to = "trial"; w.trial_passes = 0; message = `${name} starts a new trial with fresh gold.`; }
      else if (from === "cut_off") { to = "standard"; w.flagged = true; message = "Reinstated as standard and flagged. Work that was already rejected stays rejected; exclusions and reversals already applied stay; a recheck that is still running is not cancelled."; }
      else { to = "standard"; if (body.clear_flag === true) w.flagged = false; message = `${name} is back to standard${w.flagged ? " and still flagged" : ", flag cleared"}.`; }
      break;
  }
  w.status = to;
  w.status_version += 1;
  const at = iso(now);
  if (sagaKind) {
    const queued = Math.max(12, Math.min(w.labels_total, 60));
    const s = { saga_id: crypto.randomUUID(), kind: sagaKind, state: "running" as const, queued, passed: 0, failed: 0, created_at: at, updated_at: at, startMs: now, doneLogged: false };
    w.sagas.unshift(s);
    saga = sagaView(s);
    w.history.unshift({ entry_id: `ss-${s.saga_id}`, at, kind: "saga_started", saga_id: s.saga_id, saga_kind: sagaKind, saga_state: "running", detail: {} });
  }
  w.history.unshift({
    entry_id: `ao-${w.worker_id}-${w.status_version}`, at, kind: "admin_override", action: a, admin_id: admin, note: body.note.trim(), from_status: from, to_status: to,
    reason: "admin_override", detail: { status_version: w.status_version },
  });
  return { ok: true, result: { action: a, from_status: from, to_status: to, saga, message, worker: { ...listItem(w, now), saga } } };
}

