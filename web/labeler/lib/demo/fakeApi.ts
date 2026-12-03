/**
 * Demo-mode Corpus API: a TypeScript port of dev/fake_api.py (which wraps corpus/api/app.py +
 * corpus/api/fakes.py). Same endpoints, status codes, error envelope, Idempotency-Key replay
 * (`Idempotent-Replay: true`), `Retry-After: 1` on 503, seeded workers/tasks and /dev/* test hooks.
 *
 * STATE LIVES IN MODULE MEMORY (kept on globalThis so dev HMR does not drop it). On Vercel/serverless each
 * warm instance has its own copy and it resets on cold start, so a demo session may occasionally see its
 * queue/ladder re-seeded. Acceptable for a visual demo; the real deployment uses the real API on AWS.
 *
 * Differences from the Python fake are listed at the bottom of this file.
 */
import { SAMPLE_WEBM_BASE64 } from "./sampleWebm";

// ---------------------------------------------------------------------------- types

type TaskKind = "label" | "double_label" | "gold" | "review" | "recheck";
type WorkerStatus = "trial" | "trial_failed" | "standard" | "probation" | "flagged" | "reviewer" | "cut_off";
type Role = "labeler" | "reviewer";

interface AssetView {
  asset_id: string; media_type: string; thumb_url: string | null; media_url: string | null;
  work_url: string | null; width: number | null; height: number | null; duration_ms: number | null;
}
interface ProjectClass { id: string; label_en: string; label_es: string; color: string }
interface ProjectBrief {
  name: string; classes: ProjectClass[]; instructions_md: string; multi_label: boolean; config_version: number;
  class_examples: Record<string, { positive: string[]; negative: string[] }>; fix_allowed: boolean;
}
interface Lease {
  task_ref: string; kind: TaskKind; project_id: string; lease_token: number; expires_at: Date;
  asset: AssetView; schema_id: string; schema_version: number; label_under_review: Record<string, unknown> | null;
  project: ProjectBrief;
}
interface WorkerView {
  worker_id: string; status: WorkerStatus; status_version: number; flagged: boolean;
  trial_passes: number; checks_passed: number; checks_failed: number;
}
interface LogEntry { [k: string]: unknown }

type Outcome = "approved" | "corrected" | "rejected" | "pending" | "passed" | "failed";
/** One row per label a worker sent (feedback / My work). Gold rows never keep the label or the answer. */
interface WorkRec {
  feedback_id: string; task_ref: string; at: number; upd: number; outcome: Outcome;
  source: "review" | "correction" | "admin" | "gold"; severity: "minor" | "major" | null;
  kind: TaskKind; project_id: string; schema_id: string; schema_version: number; asset: AssetView;
  payload: Record<string, unknown> | null; corrected_payload: Record<string, unknown> | null;
  reasons: string[]; note: string | null; admin_note: string | null; seen: boolean;
}
interface CallRec {
  task_ref: string; at: number; call: "reject" | "fix"; admin_choice: "overturn" | "keep_original" | "both_wrong" | null; admin_note: string | null;
}

interface State {
  queue: Lease[];
  leased: Map<string, { worker: string; lease: Lease }>;
  engineIdem: Map<string, { hash: string; result: unknown }>;   // submit + release share this (FakeTaskEngine.idem)
  reviewIdem: Map<string, { hash: string; result: unknown }>;
  workers: Map<string, WorkerView>;
  version: number;
  work: Map<string, WorkRec[]>;                 // worker -> newest first
  calls: Map<string, { calls: number; upheld: number; items: CallRec[] }>;
  excluded: Map<string, Set<string>>;           // worker -> task refs they skipped (never served again)
  tz: Map<string, string>;                      // worker -> IANA timezone
  fail: Record<string, number>;
  log: LogEntry[];
  leaseTtl: number;
}


const PROJECT = "00000000-0000-4000-8000-000000000001";
/** classify@2 (multi-tag) demo project (decisions.md #48). */
const TAGS_PROJECT = "00000000-0000-4000-8000-000000000002";
/** classify@1 (single class, fix_allowed false): reviewers approve or reject-with-class only (decisions.md #47). */
const ONE_PROJECT = "00000000-0000-4000-8000-000000000003";
const TRIAL_SIZE = 100;
const LATE_WINDOW_MS = 30 * 60_000;

/** Demo project briefs, as the real engine puts them on every lease (decisions.md #42, #46). */
const PROJECTS: Record<string, { schema_id: string; schema_version: number; brief: ProjectBrief }> = {
  [PROJECT]: {
    schema_id: "bbox", schema_version: 1,
    brief: {
      name: "Pasture counts", multi_label: false, config_version: 1, fix_allowed: true, class_examples: {},
      classes: [
        { id: "cow", label_en: "Cow", label_es: "Vaca", color: "#1f6feb" },
        { id: "calf", label_en: "Calf", label_es: "Becerro", color: "#e4572e" },
      ],
      instructions_md:
        "Draw one box around **each** animal you can see.\n\n- **Cow**: an adult animal.\n- **Calf**: a young animal, under a year old.\n\n" +
        "Dibuja un recuadro alrededor de **cada** animal que veas. Un becerro tiene menos de un año.",
    },
  },
  [TAGS_PROJECT]: {
    schema_id: "classify", schema_version: 2,
    brief: {
      name: "Herd health tags", multi_label: true, config_version: 1, fix_allowed: true, class_examples: {},
      classes: [
        { id: "healthy", label_en: "Healthy", label_es: "Sano", color: "#2e9e5b" },
        { id: "lame", label_en: "Lame", label_es: "Cojo", color: "#d1495b" },
        { id: "thin", label_en: "Thin", label_es: "Flaco", color: "#edae49" },
        { id: "injured", label_en: "Injured", label_es: "Herido", color: "#8e44ad" },
      ],
      instructions_md:
        "Tag **every** condition you can see on the animal. Pick at least one tag.\n\n" +
        "Marca **todas** las condiciones que veas en el animal. Elige al menos una.",
    },
  },
  [ONE_PROJECT]: {
    schema_id: "classify", schema_version: 1,
    brief: {
      name: "Cow or calf?", multi_label: false, config_version: 1, fix_allowed: false, class_examples: {},
      classes: [
        { id: "cow", label_en: "Cow", label_es: "Vaca", color: "#1f6feb" },
        { id: "calf", label_en: "Calf", label_es: "Becerro", color: "#e4572e" },
      ],
      instructions_md: "Pick **one**: Cow (adult) or Calf (under a year).\n\nElige **una**: Vaca (adulta) o Becerro (menos de un año).",
    },
  },
};
const MEDIA_BASE = "/api/dev/media";   // same-origin (the Python fake used an absolute 127.0.0.1:16810 URL)

const WORKERS: [string, WorkerStatus, Partial<Pick<WorkerView, "trial_passes" | "checks_passed" | "checks_failed">>][] = [
  ["11111111-1111-4111-8111-111111111111", "trial", { trial_passes: 37 }],
  ["22222222-2222-4222-8222-222222222222", "standard", { checks_passed: 54, checks_failed: 1 }],
  ["33333333-3333-4333-8333-333333333333", "reviewer", { checks_passed: 412, checks_failed: 2 }],
  ["44444444-4444-4444-8444-444444444444", "probation", { checks_passed: 80, checks_failed: 1 }],
  ["55555555-5555-4555-8555-555555555555", "flagged", { checks_passed: 90, checks_failed: 1 }],
  ["66666666-6666-4666-8666-666666666666", "cut_off", { checks_passed: 40, checks_failed: 3 }],
  ["77777777-7777-4777-8777-777777777777", "trial_failed", { trial_passes: 12 }],
];

const POOL_KINDS: Record<string, TaskKind[]> = {
  gold: ["gold"],
  label: ["label", "double_label"],
  review: ["review", "recheck"],
};

const HTTP_STATUS: Record<string, number> = {
  NOT_FOUND: 404, INVALID_STATE: 409, LEASE_EXPIRED: 409, LEASE_MISMATCH: 409, IDEMPOTENCY_CONFLICT: 409,
  WORKER_NOT_ALLOWED: 403, TOO_MANY_LEASES: 429, INVALID_PAYLOAD: 422, UNAVAILABLE: 503,
};

class ApiError extends Error {
  constructor(public status: number, public code: string, message: string) { super(message); }
}
const corpusErr = (code: keyof typeof HTTP_STATUS, message: string) => new ApiError(HTTP_STATUS[code], code, message);
const badRequest = (message: string) => new ApiError(400, "BAD_REQUEST", message);
const invalid = (message: string) => corpusErr("INVALID_PAYLOAD", message);

// ---------------------------------------------------------------------------- helpers

const uuid = () => crypto.randomUUID();
const hex32 = () => uuid().replace(/-/g, "");

/** corpus.common.ids.task_ref: "t" + 3 hex bucket + 32 hex uuid. */
function makeRef(prefix: "t" | "d", bucket: number): string {
  return `${prefix}${bucket.toString(16).padStart(3, "0")}${hex32()}`;
}
const TASK_REF_RE = /^t[0-9a-f]{35}$/;

/** Python's UUID() accepts hyphenless, braced and urn: forms; normalise to lower-case hyphenated. */
function parseUuid(raw: unknown): string | null {
  if (typeof raw !== "string") return null;
  const h = raw.trim().replace(/^urn:uuid:/i, "").replace(/^\{|\}$/g, "").replace(/-/g, "").toLowerCase();
  if (!/^[0-9a-f]{32}$/.test(h)) return null;
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

/** sort_keys JSON, like `_h()` in fakes.py (used only to compare a replayed request with the original). */
function canon(v: unknown): string {
  if (Array.isArray(v)) return `[${v.map(canon).join(",")}]`;
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    return `{${Object.keys(o).sort().map((k) => `${JSON.stringify(k)}:${canon(o[k])}`).join(",")}}`;
  }
  return JSON.stringify(v) ?? "null";
}

function leaseJson(l: Lease) {
  return {
    task_ref: l.task_ref, kind: l.kind, project_id: l.project_id, lease_token: l.lease_token,
    expires_at: l.expires_at.toISOString(), asset: l.asset, schema_id: l.schema_id,
    schema_version: l.schema_version, label_under_review: l.label_under_review, project: l.project,
  };
}

/** Classes a payload names (corpus.core.tasks.schemas.payload_classes); malformed parts are skipped. */
function payloadClasses(schemaId: string, payload: Record<string, unknown>): unknown[] {
  const items = (k: string) => (Array.isArray(payload[k]) ? (payload[k] as unknown[]) : []);
  const field = (k: string) => (x: unknown) => (isObj(x) ? x[k] : undefined);
  if (schemaId === "bbox") return items("boxes").map(field("cls")).filter((c) => c !== undefined);
  if (schemaId === "segment") return items("segments").map(field("label")).filter((c) => c !== undefined);
  if (schemaId === "classify") return Array.isArray(payload.tags) ? payload.tags : payload.cls !== undefined ? [payload.cls] : [];
  return [];
}

/** validate_for_project, class-membership half (plus classify@2's 1..50 unique tags). */
function checkProjectPayload(l: Lease, payload: Record<string, unknown>): void {
  if (l.schema_id === "classify" && l.schema_version === 2) {
    const tags = payload.tags;
    if (!Array.isArray(tags) || tags.length < 1 || tags.length > 50 || new Set(tags).size !== tags.length
        || !tags.every((t) => typeof t === "string" && t.length > 0)) {
      throw invalid("classify@2 payload invalid at tags: 1..50 distinct class ids required");
    }
  }
  const allowed = new Set(l.project.classes.map((c) => c.id));
  if (!allowed.size) return;
  for (const c of payloadClasses(l.schema_id, payload)) {
    if (typeof c !== "string" || !allowed.has(c)) throw invalid(`payload invalid: ${JSON.stringify(c)} is not a class of this project`);
  }
}

// ---------------------------------------------------------------------------- seed data

function makeAsset(mediaType: string, n: number, withMedia: boolean): AssetView {
  const video = mediaType === "video";
  const [width, height] = video ? [1280, 720] : n % 2 ? [1024, 768] : [800, 600];
  const url = !withMedia ? null : video ? `${MEDIA_BASE}/sample.webm` : `${MEDIA_BASE}/${mediaType}-${n}.svg`;
  return {
    asset_id: uuid(), media_type: mediaType, thumb_url: url, media_url: url, work_url: url, width, height,
    duration_ms: video ? 12_000 : null,
  };
}


// ---- My work, feedback, reviewer calls (seed + helpers; shapes: docs/contracts/workers-feedback-examples.json) ----

const W_TRIAL = "11111111-1111-4111-8111-111111111111";
const W_STANDARD = "22222222-2222-4222-8222-222222222222";
const W_REVIEWER = "33333333-3333-4333-8333-333333333333";
const MIN = 60_000;
const OUTCOME_SOURCE: Record<Outcome, WorkRec["source"]> = {
  approved: "review", corrected: "correction", rejected: "admin", pending: "review", passed: "gold", failed: "gold",
};

function localDay(ms: number, tz: string | undefined): string {
  try {
    return new Intl.DateTimeFormat("en-CA", { timeZone: tz || "UTC", year: "numeric", month: "2-digit", day: "2-digit" }).format(ms);
  } catch { return new Date(ms).toISOString().slice(0, 10); }
}

function seedWork(s: State): void {
  const boxes = (dx = 0, cls2 = "calf"): Record<string, unknown> => ({
    boxes: [{ x: 120 + dx, y: 90, w: 220, h: 160, cls: "cow" }, { x: 430, y: 260, w: 140, h: 120, cls: cls2 }],
  });
  const rec = (outcome: Outcome, kind: TaskKind, project: string, n: number, minAgo: number,
               o: Partial<Pick<WorkRec, "payload" | "corrected_payload" | "reasons" | "note" | "admin_note" | "seen" | "severity" | "source">> = {}): WorkRec => ({
    feedback_id: uuid(), task_ref: makeRef("t", n % 4096), at: Date.now() - (minAgo + 1) * MIN, upd: Date.now() - minAgo * MIN, outcome,
    source: o.source ?? OUTCOME_SOURCE[outcome], severity: o.severity ?? null, kind, project_id: project,
    schema_id: PROJECTS[project].schema_id, schema_version: PROJECTS[project].schema_version,
    asset: makeAsset("image", n, true),
    payload: kind === "gold" ? null : o.payload ?? boxes(), corrected_payload: kind === "gold" ? null : o.corrected_payload ?? null,
    reasons: o.reasons ?? [], note: o.note ?? null, admin_note: o.admin_note ?? null, seen: o.seen ?? true,
  });
  // the standard labeler ("test"): approved, in review, two corrections, one rejection, one approval she has not seen
  s.work.set(W_STANDARD, [
    rec("approved", "label", PROJECT, 700, 4, { seen: false }),
    rec("corrected", "label", PROJECT, 702, 9, {
      payload: { boxes: [{ x: 120, y: 90, w: 220, h: 160, cls: "cow" }, { x: 430, y: 260, w: 140, h: 120, cls: "cow" }] },
      corrected_payload: boxes(0, "calf"), severity: "major", reasons: ["wrong_class"], note: "The small one on the right is a calf.", seen: false,
    }),
    rec("corrected", "label", TAGS_PROJECT, 704, 15, {
      payload: { tags: ["healthy"] }, corrected_payload: { tags: ["lame", "thin"] }, severity: "major", reasons: ["wrong_class"], note: "It limps and is thin.", seen: false,
    }),
    rec("rejected", "label", PROJECT, 706, 22, {
      payload: { boxes: [{ x: 120, y: 90, w: 220, h: 160, cls: "cow" }] }, reasons: ["missed_object", "box_too_loose"],
      admin_note: "Two animals were missed.", seen: false,
    }),
    rec("pending", "label", PROJECT, 708, 30),
    rec("approved", "label", PROJECT, 710, 41),
    rec("approved", "label", PROJECT, 712, 55),
    rec("approved", "label", PROJECT, 714, 70),
    rec("approved", "label", PROJECT, 716, 90),
    rec("approved", "label", PROJECT, 718, 26 * 60),
  ]);
  // a trial worker: pass or fail per practice task, never the answer
  s.work.set(W_TRIAL, [
    rec("failed", "gold", PROJECT, 720, 6, { seen: false }),
    rec("passed", "gold", PROJECT, 722, 12),
    rec("passed", "gold", PROJECT, 724, 18),
    rec("passed", "gold", PROJECT, 726, 25),
  ]);
  s.work.set(W_REVIEWER, [rec("approved", "label", PROJECT, 730, 14), rec("approved", "label", PROJECT, 732, 40)]);

  const call = (n: number, c: CallRec["call"], choice: CallRec["admin_choice"], note: string | null, minAgo: number): CallRec =>
    ({ task_ref: makeRef("t", n), at: Date.now() - minAgo * MIN, call: c, admin_choice: choice, admin_note: note });
  s.calls.set(W_REVIEWER, {
    calls: 31, upheld: 24, items: [
      call(740, "reject", "overturn", "The box is fine; the pole is not an animal.", 120),
      call(742, "fix", "keep_original", null, 600),
      call(744, "reject", "both_wrong", "Both versions miss the calf at the back.", 2 * 24 * 60),
    ],
  });
}

const feedbackJson = (r: WorkRec) => ({
  feedback_id: r.feedback_id, task_ref: r.task_ref, created_at: new Date(r.at).toISOString(), updated_at: new Date(r.upd).toISOString(),
  source: r.source, outcome: r.outcome, severity: r.severity, is_recheck: false, seen: r.seen, has_detail: r.kind !== "gold",
});

function myWork(s: State, worker: string): WorkRec[] {
  return [...(s.work.get(worker) ?? [])].sort((a, b) => b.upd - a.upd);
}

function meJson(s: State, worker: string) {
  const w = getWorker(s, worker);
  const tz = s.tz.get(worker);
  const rows = myWork(s, worker);
  const day = localDay(Date.now(), tz);
  const mine = rows.filter((r) => localDay(r.at, tz) === day);
  const unseen = rows.filter((r) => !r.seen);
  return {
    ...w, timezone: tz ?? null, trial_size: TRIAL_SIZE, today: day, labels_today: mine.length,
    approved_today: mine.filter((r) => r.outcome === "approved" || r.outcome === "passed").length,
    corrected_today: mine.filter((r) => r.outcome === "corrected").length,
    feedback_unseen: unseen.length, corrections_unseen: unseen.filter((r) => r.outcome === "corrected").length,
  };
}

function feedbackDetail(r: WorkRec) {
  const p = PROJECTS[r.project_id];
  return {
    feedback: feedbackJson(r), asset: r.asset, project: p.brief, schema_id: r.schema_id, schema_version: r.schema_version,
    original: { payload: r.payload ?? {}, created_at: new Date(r.at).toISOString() },
    corrected: r.corrected_payload
      ? { payload: r.corrected_payload, created_at: new Date(r.upd).toISOString(), severity: r.severity, score: r.severity === "minor" ? 0.93 : 0.4 } : null,
    reason: r.reasons.length || r.note ? { chips: r.reasons, note: r.note } : null,
    admin_note: r.admin_note,
  };
}

function recordWork(s: State, worker: string, lease: Lease, payload: Record<string, unknown>): void {
  const gold = lease.kind === "gold";
  const outcome: Outcome = gold ? "passed" : lease.kind === "double_label" ? "pending" : "approved";
  const rows = s.work.get(worker) ?? [];
  rows.push({
    feedback_id: uuid(), task_ref: lease.task_ref, at: Date.now(), upd: Date.now(), outcome, source: OUTCOME_SOURCE[outcome], severity: null,
    kind: lease.kind, project_id: lease.project_id, schema_id: lease.schema_id, schema_version: lease.schema_version, asset: lease.asset,
    payload: gold ? null : payload, corrected_payload: null, reasons: [], note: null, admin_note: null, seen: true,
  });
  s.work.set(worker, rows);
}

function skipTask(s: State, worker: string, ref: string): void {
  const set = s.excluded.get(worker) ?? new Set<string>();
  set.add(ref);
  s.excluded.set(worker, set);
}

function seed(s: State): void {
  s.queue = [];
  s.leased.clear();
  s.engineIdem.clear();
  s.reviewIdem.clear();
  s.workers.clear();
  s.work.clear(); s.calls.clear(); s.excluded.clear(); s.tz.clear();
  for (const [id, status, counts] of WORKERS) {
    s.workers.set(id, {
      worker_id: id, status, status_version: 1, flagged: status === "flagged",
      trial_passes: counts.trial_passes ?? 0, checks_passed: counts.checks_passed ?? 0, checks_failed: counts.checks_failed ?? 0,
    });
  }
  const add = (kind: TaskKind, n: number, media = "image", withMedia = true, review: Record<string, unknown> | null = null,
               project = PROJECT) => {
    const p = PROJECTS[project];
    s.queue.push({
      task_ref: makeRef("t", n % 4096), kind, project_id: project, lease_token: 0, expires_at: new Date(),
      asset: makeAsset(media, n, withMedia), schema_id: p.schema_id, schema_version: p.schema_version,
      label_under_review: review, project: p.brief,
    });
  };
  for (let i = 0; i < 40; i++) {
    add("label", i, "image", i % 3 !== 2);                         // every third: media missing (placeholder)
    if (i % 10 === 5) add("label", 100 + i, "video", i === 5 || i === 25);   // 2 playable, 2 missing
  }
  for (let i = 0; i < 40; i++) add("gold", 200 + i, "image", i % 2 === 0);
  // classify@2 demo project: a few label, gold and review tasks
  for (let i = 0; i < 6; i++) add("label", 400 + i, "image", true, null, TAGS_PROJECT);
  for (let i = 0; i < 3; i++) add("gold", 410 + i, "image", true, null, TAGS_PROJECT);
  for (let i = 0; i < 3; i++) add("review", 420 + i, "image", true, { tags: i % 2 ? ["lame", "thin"] : ["healthy"] }, TAGS_PROJECT);
  // classify@1 demo project: no fix, so the reviewer sees Approve / Reject (with the right class)
  for (let i = 0; i < 6; i++) add("label", 500 + i, "image", true, null, ONE_PROJECT);
  for (let i = 0; i < 3; i++) add("review", 520 + i, "image", true, { cls: i % 2 ? "calf" : "cow" }, ONE_PROJECT);
  seedWork(s);
  for (let i = 0; i < 20; i++) {
    add(i % 4 ? "review" : "recheck", 300 + i, "image", i % 3 !== 2, {
      boxes: [
        { x: 120 + 10 * i, y: 90, w: 220, h: 160, cls: "cow" },
        { x: 430, y: 260 + 5 * i, w: 140, h: 120, cls: "calf" },
      ],
    });
  }
}

const g = globalThis as unknown as { __corpusDemoState?: State };
function state(): State {
  if (!g.__corpusDemoState) {
    const s: State = {
      queue: [], leased: new Map(), engineIdem: new Map(), reviewIdem: new Map(), workers: new Map(),
      version: 0, fail: {}, log: [], leaseTtl: 600,
      work: new Map(), calls: new Map(), excluded: new Map(), tz: new Map(),
    };
    seed(s);
    g.__corpusDemoState = s;
  }
  return g.__corpusDemoState;
}

// ---------------------------------------------------------------------------- engine (DevEngine / FakeTaskEngine)

function maybeFail(s: State, op: string): void {
  if ((s.fail[op] ?? 0) > 0) {
    s.fail[op] -= 1;
    throw corpusErr("UNAVAILABLE", `dev: injected 503 on ${op}`);
  }
}

/** DevLadder.get_worker: unknown ids are auto-enrolled as `trial`. */
function getWorker(s: State, id: string): WorkerView {
  let w = s.workers.get(id);
  if (!w) {
    w = { worker_id: id, status: "trial", status_version: 1, flagged: false, trial_passes: 0, checks_passed: 0, checks_failed: 0 };
    s.workers.set(id, w);
  }
  return w;
}

function bump(s: State, id: string, field: "trial_passes" | "checks_passed"): void {
  const w = s.workers.get(id);
  if (w) s.workers.set(id, { ...w, [field]: w[field] + 1 });
}

function poolFor(status: WorkerStatus, role: Role): string {
  if (status === "trial_failed" || status === "cut_off") throw corpusErr("WORKER_NOT_ALLOWED", `worker status ${status} may not claim`);
  if (role === "reviewer") {
    if (status !== "reviewer") throw corpusErr("WORKER_NOT_ALLOWED", "only reviewers may claim review/recheck tasks");
    return "review";
  }
  return status === "trial" ? "gold" : "label";
}

function claim(s: State, worker: string, projectId: string, role: Role): Lease | null {
  maybeFail(s, "claim");
  const kinds = POOL_KINDS[poolFor(getWorker(s, worker).status, role)];
  let mine = 0;
  for (const v of s.leased.values()) if (v.worker === worker) mine++;
  if (mine >= 3) throw corpusErr("TOO_MANY_LEASES", "max 3 active leases");
  const skipped = s.excluded.get(worker);
  const i = s.queue.findIndex((l) => kinds.includes(l.kind) && l.project_id === projectId && !skipped?.has(l.task_ref));
  if (i < 0) return null;
  const [q] = s.queue.splice(i, 1);
  s.version += 1;
  const lease: Lease = { ...q, lease_token: s.version, expires_at: new Date(Date.now() + s.leaseTtl * 1000) };
  s.leased.set(lease.task_ref, { worker, lease });
  return lease;
}

/**
 * Late submit (ui-stage plan): an expired lease is still accepted when the task is untouched (still ours,
 * same token) and the lease ended at most 30 minutes ago; anyone else claiming it first (/dev/steal) bumps the token.
 */
function checkLease(s: State, worker: string, ref: string, token: number, allowLate = false): Lease {
  const hit = s.leased.get(ref);
  if (!hit) throw corpusErr("NOT_FOUND", `task ${ref}`);
  if (hit.worker !== worker || hit.lease.lease_token !== token) throw corpusErr("LEASE_MISMATCH", "lease mismatch");
  const over = Date.now() - hit.lease.expires_at.getTime();
  if (over > 0 && !(allowLate && over <= LATE_WINDOW_MS)) throw corpusErr("LEASE_EXPIRED", "lease expired");
  return hit.lease;
}

function submit(s: State, worker: string, ref: string, key: string, req: { lease_token: number; schema_id: string; schema_version: number; payload: Record<string, unknown> }) {
  maybeFail(s, "submit");
  const kind = s.leased.get(ref)?.lease.kind;
  const result = ((): { res: unknown; replayed: boolean } => {
    const hash = canon(["submit", ref, req]);
    const ik = `${worker}|${key}`;
    const hit = s.engineIdem.get(ik);
    if (hit) {
      if (hit.hash !== hash) throw corpusErr("IDEMPOTENCY_CONFLICT", "key reused with a different request");
      return { res: hit.result, replayed: true };
    }
    if (kind === "review") throw corpusErr("INVALID_STATE", "not a label task");
    const lease = checkLease(s, worker, ref, req.lease_token, true);
    if (req.payload.invalid) throw corpusErr("INVALID_PAYLOAD", "payload does not match schema");
    checkProjectPayload(lease, req.payload);
    const late = lease.expires_at.getTime() < Date.now();
    s.leased.delete(ref);
    recordWork(s, worker, lease, req.payload);
    const res = { label_id: uuid(), task_ref: lease.task_ref, next_state: "approved", late };
    s.engineIdem.set(ik, { hash, result: res });
    return { res, replayed: false };
  })();
  s.log.push({ op: "submit", worker_id: worker, key, task_ref: ref, replayed: result.replayed, payload: req.payload });
  if (!result.replayed) bump(s, worker, kind === "gold" ? "trial_passes" : "checks_passed");
  return result;
}

function release(s: State, worker: string, ref: string, key: string, token: number, skip?: { reason: string | null }): boolean {
  const hash = canon(["release", ref, skip ? { lease_token: token, skip: true, reason: skip.reason } : { lease_token: token }]);
  const ik = `${worker}|${key}`;
  const hit = s.engineIdem.get(ik);
  if (hit) {
    if (hit.hash !== hash) throw corpusErr("IDEMPOTENCY_CONFLICT", "key reused with a different request");
    return true;
  }
  const lease = checkLease(s, worker, ref, token);
  if (skip && lease.kind === "gold") throw corpusErr("INVALID_STATE", "a practice task cannot be skipped");
  s.leased.delete(ref);
  s.queue.push(lease);
  // a skip excludes the worker from this task for good, in the same step as the release (TaskSkipped)
  if (skip) { skipTask(s, worker, ref); s.log.push({ op: "skip", worker_id: worker, task_ref: ref, reason: skip.reason }); }
  s.engineIdem.set(ik, { hash, result: null });
  return false;
}

// ---- review fix scoring (corpus/core/review/fix.py over corpus/core/consensus/comparers.py) ----
// A compact port for the demo only: bbox_iou (class-aware greedy matching, iou_min 0.9),
// tags_jaccard (0.8), classify_exact. The real screens call /preview-fix, never this code.

type Box = { x: number; y: number; w: number; h: number; cls: string };

function iou(p: Box, q: Box): number {
  if (p.x === q.x && p.y === q.y && p.w === q.w && p.h === q.h) return 1;
  const iw = Math.min(p.x + p.w, q.x + q.w) - Math.max(p.x, q.x);
  const ih = Math.min(p.y + p.h, q.y + q.h) - Math.max(p.y, q.y);
  if (iw <= 0 || ih <= 0) return 0;
  const inter = iw * ih;
  const union = p.w * p.h + q.w * q.h - inter;
  return union > 0 ? Math.min(1, inter / union) : 0;
}

function greedy<T>(a: T[], b: T[], sim: (x: T, y: T) => number): [number, number, number][] {
  const c: [number, number, number][] = [];
  a.forEach((x, i) => b.forEach((y, j) => { const v = sim(x, y); if (v > 0) c.push([i, j, v]); }));
  c.sort((u, v) => v[2] - u[2] || u[0] - v[0] || u[1] - v[1]);
  const ua = new Set<number>(), ub = new Set<number>(), out: [number, number, number][] = [];
  for (const [i, j, v] of c) if (!ua.has(i) && !ub.has(j)) { ua.add(i); ub.add(j); out.push([i, j, v]); }
  return out;
}

function compareBoxes(a: Box[], b: Box[], min = 0.9): [number, boolean] {
  const n = Math.max(a.length, b.length);
  if (n === 0) return [1, true];
  let sameCount = a.length === b.length, nSame = 0, sum = 0, allOk = true;
  const usedA = new Set<number>(), usedB = new Set<number>();
  for (const cls of new Set([...a, ...b].map((x) => x.cls))) {
    const ia = a.map((x, i) => [x, i] as const).filter(([x]) => x.cls === cls);
    const ib = b.map((x, i) => [x, i] as const).filter(([x]) => x.cls === cls);
    if (ia.length !== ib.length) sameCount = false;
    for (const [i, j, v] of greedy(ia.map(([x]) => x), ib.map(([x]) => x), iou)) {
      usedA.add(ia[i][1]); usedB.add(ib[j][1]); nSame++; sum += v; if (v < min) allOk = false;
    }
  }
  const ra = a.filter((_, i) => !usedA.has(i)), rb = b.filter((_, j) => !usedB.has(j));
  for (const [, , v] of greedy(ra, rb, iou)) sum += v;
  return [Math.min(1, sum / n), sameCount && nSame === a.length && allOk];
}

function scoreCorrection(l: Lease, original: Record<string, unknown>, corrected: Record<string, unknown>): [number, boolean] {
  checkProjectPayload(l, corrected);
  if (l.schema_id === "bbox") {
    if (!Array.isArray(corrected.boxes)) throw invalid("bbox@1 payload invalid at <root>: 'boxes' is a required property");
    return compareBoxes((original.boxes as Box[]) ?? [], corrected.boxes as Box[]);
  }
  if (l.schema_id === "classify" && l.schema_version === 2) {
    const a = new Set((original.tags as string[]) ?? []), b = new Set(corrected.tags as string[]);
    const union = new Set([...a, ...b]).size;
    const score = union === 0 ? 1 : [...a].filter((t) => b.has(t)).length / union;
    return [score, score >= 0.8];
  }
  if (l.schema_id === "classify") {
    if (typeof corrected.cls !== "string") throw invalid("classify@1 payload invalid at <root>: 'cls' is a required property");
    const same = corrected.cls === original.cls;
    return [same ? 1 : 0, same];
  }
  const same = JSON.stringify(original) === JSON.stringify(corrected);
  return [same ? 1 : 0, same];
}

function scoreFix(l: Lease, corrected: Record<string, unknown>): { severity: "minor" | "major"; score: number } {
  if (!l.project.fix_allowed) throw invalid(`${l.schema_id}@${l.schema_version} projects have no fix: reject and name the correct class`);
  const [score, agreed] = scoreCorrection(l, l.label_under_review ?? {}, corrected);
  return { severity: agreed ? "minor" : "major", score };
}

function reviewLease(s: State, reviewer: string, ref: string, token: number): Lease {
  const lease = checkLease(s, reviewer, ref, token);
  if (lease.kind !== "review" && lease.kind !== "recheck") throw corpusErr("INVALID_STATE", "not a review task");
  return lease;
}

function previewFix(s: State, reviewer: string, ref: string, req: { lease_token: number; corrected_payload: Record<string, unknown> }) {
  maybeFail(s, "preview-fix");
  return scoreFix(reviewLease(s, reviewer, ref, req.lease_token), req.corrected_payload);
}

type DecideReq = {
  lease_token: number; decision: "approve" | "reject" | "fix"; reason: string | null;
  corrected_payload: Record<string, unknown> | null;
};

function decide(s: State, reviewer: string, ref: string, key: string, req: DecideReq) {
  maybeFail(s, "decide");
  const run = (): { res: unknown; replayed: boolean } => {
    const hash = canon(["decide", ref, req]);
    const ik = `${reviewer}|${key}`;
    const hit = s.reviewIdem.get(ik);
    if (hit) {
      if (hit.hash !== hash) throw corpusErr("IDEMPOTENCY_CONFLICT", "key reused with a different request");
      return { res: hit.result, replayed: true };
    }
    if (req.decision === "fix" && !req.corrected_payload) throw invalid("decision 'fix' needs corrected_payload");
    if (req.decision === "approve" && req.corrected_payload) throw invalid("decision 'approve' takes no corrected_payload");
    const lease = reviewLease(s, reviewer, ref, req.lease_token);
    let severity: "minor" | "major" | null = null, score: number | null = null, rejected = req.decision === "reject";
    if (req.decision === "fix") {
      ({ severity, score } = scoreFix(lease, req.corrected_payload!));
      rejected = severity === "major";
    } else if (req.decision === "reject" && !lease.project.fix_allowed) {
      if (!req.corrected_payload) {
        if (lease.project.classes.length) throw invalid("a reject on a single-choice classification project must name the correct class");
      } else {
        const [sc, agreed] = scoreCorrection(lease, lease.label_under_review ?? {}, req.corrected_payload);
        if (agreed) throw invalid("the corrected class is the label's own class: approve it, or name a different class");
        score = sc;
      }
    } else if (req.corrected_payload) {
      throw invalid("corrected_payload is only sent with decision 'fix'");
    }
    s.leased.delete(ref);
    const bucket = parseInt(ref.slice(1, 4), 16);
    const res = {
      review_id: uuid(), task_ref: ref, reviewed_task_ref: makeRef("t", bucket),
      reviewed_task_state: rejected ? "disputed" : "approved", dispute_ref: rejected ? makeRef("d", bucket) : null,
      correction_id: req.corrected_payload ? uuid() : null, severity, score,
    };
    s.reviewIdem.set(ik, { hash, result: res });
    return { res, replayed: false };
  };
  const out = run();
  s.log.push({ op: "decide", worker_id: reviewer, key, task_ref: ref, replayed: out.replayed, decision: req.decision,
               reason: req.reason, corrected_payload: req.corrected_payload });
  return out;
}

// ---------------------------------------------------------------------------- request parsing / validation

const SKIP_REASONS = new Set(["cant_see", "not_sure", "image_broken", "other"]);
const OK_ROLE = new Set(["labeler", "reviewer"]);
const OK_STATUS = new Set(["trial", "trial_failed", "standard", "probation", "flagged", "reviewer", "cut_off"]);
const OK_DISPUTE_KIND = new Set(["consensus_disagreement", "review_rejected", "recheck_failed", "gold_failed"]);

const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const isInt = (v: unknown): v is number => typeof v === "number" && Number.isInteger(v);
const asInt = (v: unknown): number | null => (isInt(v) ? v : typeof v === "string" && /^[+-]?\d+$/.test(v.trim()) ? parseInt(v, 10) : null);

/** Collect pydantic-style field errors, then throw one 422. */
class Fields {
  errs: string[] = [];
  constructor(private body: unknown) {
    if (!isObj(body)) this.errs.push("body: Input should be a valid dictionary or object to extract fields from");
  }
  private get o(): Record<string, unknown> { return isObj(this.body) ? this.body : {}; }
  private missing(k: string) { this.errs.push(`body.${k}: Field required`); }
  uuid(k: string): string { const v = this.o[k]; if (v === undefined) { if (isObj(this.body)) this.missing(k); return ""; } const u = parseUuid(v); if (!u) this.errs.push(`body.${k}: Input should be a valid UUID`); return u ?? ""; }
  int(k: string): number { const v = this.o[k]; if (v === undefined) { if (isObj(this.body)) this.missing(k); return 0; } const n = asInt(v); if (n === null) this.errs.push(`body.${k}: Input should be a valid integer`); return n ?? 0; }
  str(k: string, max?: number): string { const v = this.o[k]; if (v === undefined) { if (isObj(this.body)) this.missing(k); return ""; } if (typeof v !== "string") { this.errs.push(`body.${k}: Input should be a valid string`); return ""; } if (max && v.length > max) this.errs.push(`body.${k}: String should have at most ${max} characters`); return v; }
  optStr(k: string, max: number): string | null { const v = this.o[k]; if (v === undefined || v === null) return null; return this.str(k, max); }
  optObj(k: string): Record<string, unknown> | null { const v = this.o[k]; if (v === undefined || v === null) return null; return this.obj(k); }
  obj(k: string): Record<string, unknown> { const v = this.o[k]; if (v === undefined) { if (isObj(this.body)) this.missing(k); return {}; } if (!isObj(v)) { this.errs.push(`body.${k}: Input should be a valid dictionary`); return {}; } return v; }
  oneOf<T extends string>(k: string, ok: Set<string>, dflt?: T): T { const v = this.o[k]; if (v === undefined || v === null) { if (dflt === undefined && isObj(this.body)) this.missing(k); return (dflt ?? "") as T; } if (typeof v !== "string" || !ok.has(v)) { this.errs.push(`body.${k}: Input should be ${[...ok].map((x) => `'${x}'`).join(", ")}`); return (dflt ?? "") as T; } return v as T; }
  done(): void { if (this.errs.length) throw invalid(this.errs.slice(0, 5).join("; ")); }
}

interface Ctx { req: Request; url: URL; body: unknown; bodyPresent: boolean }

function workerDep(c: Ctx): string {
  const raw = c.req.headers.get("x-worker-id");
  if (!raw) throw badRequest("missing X-Worker-Id header");
  const u = parseUuid(raw);
  if (!u) throw badRequest("X-Worker-Id must be a UUID");
  return u;
}
function adminDep(c: Ctx): void {
  if (c.req.headers.get("x-admin") !== "1") throw corpusErr("WORKER_NOT_ALLOWED", "admin only");
}
function idemDep(c: Ctx): string {
  const key = c.req.headers.get("idempotency-key");
  if (!key) throw badRequest("missing Idempotency-Key header");
  if (key.length < 1 || key.length > 128) throw badRequest("Idempotency-Key must be 1..128 characters");
  return key;
}
function refDep(ref: string): string {
  if (!TASK_REF_RE.test(ref)) throw corpusErr("NOT_FOUND", `task ${ref}`);
  return ref;
}
function intQuery(url: URL, name: string, dflt: number, min?: number, max?: number): number {
  const raw = url.searchParams.get(name);
  if (raw === null) return dflt;
  const n = asInt(raw);
  if (n === null || (min !== undefined && n < min) || (max !== undefined && n > max)) {
    throw invalid(`query.${name}: Input should be a valid integer${min !== undefined ? ` between ${min} and ${max ?? "inf"}` : ""}`);
  }
  return n;
}

// ---------------------------------------------------------------------------- responses

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json", ...headers } });
}
function errResponse(status: number, code: string, message: string): Response {
  return json(status, { error: { code, message } }, status === 503 ? { "Retry-After": "1" } : {});
}
const replayHeaders = (replayed: boolean): Record<string, string> => (replayed ? { "Idempotent-Replay": "true" } : {});

// ---------------------------------------------------------------------------- media

const PALETTE = ["#6b8f4e", "#a3884f", "#4f7a8f", "#8f6b4f", "#5d8f6b"];
const xml = (t: string) => t.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

/** Port of media_svg(); the name is XML-escaped (the Python fake interpolated it raw). */
function mediaSvg(name: string): string {
  let n = 0;
  for (const ch of name) n += ch.codePointAt(0)!;
  const [w, h] = /[13579]$/.test(name) ? [1024, 768] : [800, 600];
  const sky = PALETTE[n % 5], ground = PALETTE[(n + 2) % 5];
  let blobs = "";
  for (let k = 1; k < 5; k++) {
    blobs += `<ellipse cx="${(n * (k + 3) * 37) % (w - 120) + 60}" cy="${h * 0.55 + (n * (k + 1) * 13) % (h * 0.35)}" ` +
      `rx="${40 + (n * k) % 50}" ry="${25 + (n * k) % 30}" fill="#2f2a24" opacity="0.8"/>`;
  }
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}">` +
    `<rect width="${w}" height="${h * 0.5}" fill="${sky}"/><rect y="${h * 0.5}" width="${w}" height="${h * 0.5}" fill="${ground}"/>` +
    `${blobs}<text x="16" y="36" font-family="sans-serif" font-size="24" fill="#fff">dev media ${xml(name)}</text></svg>`;
}

let webm: Uint8Array | null = null;
function sampleWebm(): Uint8Array {
  return (webm ??= Uint8Array.from(Buffer.from(SAMPLE_WEBM_BASE64, "base64")));
}

// ---------------------------------------------------------------------------- router

type Handler = (c: Ctx, p: string[]) => Response | Promise<Response>;
interface Route { method: string; re: RegExp; run: Handler }

const routes: Route[] = [
  { method: "GET", re: /^\/healthz$/, run: () => json(200, { status: "ok" }) },
  { method: "GET", re: /^\/readyz$/, run: () => json(200, { status: "ready" }) },
  { method: "GET", re: /^\/metrics$/, run: () => new Response("# demo mode: no metrics\n", { headers: { "content-type": "text/plain; version=0.0.4; charset=utf-8" } }) },

  {
    method: "POST", re: /^\/v1\/tasks\/claim$/, run: (c) => {
      const wid = workerDep(c);
      const f = new Fields(c.body);
      const project = f.uuid("project_id");
      const role = f.oneOf<Role>("role", OK_ROLE, "labeler");
      f.done();
      const lease = claim(state(), wid, project, role);
      return lease ? json(200, leaseJson(lease)) : new Response(null, { status: 204 });
    },
  },
  {
    method: "POST", re: /^\/v1\/tasks\/([^/]+)\/submit$/, run: (c, [ref0]) => {
      const wid = workerDep(c); const key = idemDep(c); const ref = refDep(ref0);
      const f = new Fields(c.body);
      const req = { lease_token: f.int("lease_token"), schema_id: f.str("schema_id"), schema_version: f.int("schema_version"), payload: f.obj("payload") };
      f.done();
      const { res, replayed } = submit(state(), wid, ref, key, req);
      return json(200, res, replayHeaders(replayed));
    },
  },
  {
    method: "POST", re: /^\/v1\/reviews\/([^/]+)\/decide$/, run: (c, [ref0]) => {
      const wid = workerDep(c); const key = idemDep(c); const ref = refDep(ref0);
      const f = new Fields(c.body);
      const req: DecideReq = {
        lease_token: f.int("lease_token"),
        decision: f.oneOf<"approve" | "reject" | "fix">("decision", new Set(["approve", "reject", "fix"])),
        reason: f.optStr("reason", 2000), corrected_payload: f.optObj("corrected_payload"),
      };
      f.done();
      const { res, replayed } = decide(state(), wid, ref, key, req);
      return json(200, res, replayHeaders(replayed));
    },
  },
  {
    method: "POST", re: /^\/v1\/reviews\/([^/]+)\/preview-fix$/, run: (c, [ref0]) => {
      const wid = workerDep(c); const ref = refDep(ref0);
      const f = new Fields(c.body);
      const req = { lease_token: f.int("lease_token"), corrected_payload: f.obj("corrected_payload") };
      f.done();
      return json(200, previewFix(state(), wid, ref, req));
    },
  },
  {
    method: "POST", re: /^\/v1\/tasks\/([^/]+)\/release$/, run: (c, [ref0]) => {
      const wid = workerDep(c); const key = idemDep(c); const ref = refDep(ref0);
      if (!isObj(c.body)) throw invalid("body: Input should be a valid dictionary");
      const token = c.body.lease_token;
      if (!isInt(token)) throw invalid("lease_token (integer) required");
      const skipping = c.body.skip === true;
      let reason: string | null = null;
      if (skipping) {
        const r = c.body.reason;
        if (r !== undefined && r !== null && (typeof r !== "string" || !SKIP_REASONS.has(r))) throw invalid("body.reason: Input should be 'cant_see', 'not_sure', 'image_broken' or 'other'");
        reason = (r as string | null | undefined) ?? null;
      }
      const replayed = release(state(), wid, ref, key, token, skipping ? { reason } : undefined);
      return json(200, { task_ref: ref, released: true, skipped: skipping }, replayHeaders(replayed));
    },
  },
  { method: "GET", re: /^\/v1\/workers\/me$/, run: (c) => json(200, meJson(state(), workerDep(c))) },
  {
    method: "POST", re: /^\/v1\/workers\/me\/timezone$/, run: (c) => {
      const wid = workerDep(c);
      const f = new Fields(c.body);
      const tz = f.str("tz", 64);
      f.done();
      try { new Intl.DateTimeFormat("en", { timeZone: tz }); } catch { throw invalid("body.tz: not an IANA time zone name"); }
      const s = state();
      const cur = s.tz.get(wid);
      if (cur && cur !== tz) throw corpusErr("INVALID_STATE", "time zone is already set");   // set once
      s.tz.set(wid, tz);
      return json(200, { timezone: tz });
    },
  },
  {
    method: "GET", re: /^\/v1\/workers\/me\/feedback$/, run: (c) => {
      const wid = workerDep(c); const s = state();
      const limit = intQuery(c.url, "limit", 20, 1, 100);
      const from = intQuery(c.url, "cursor", 0, 0);
      const all = myWork(s, wid);
      return json(200, {
        items: all.slice(from, from + limit).map(feedbackJson), next_cursor: from + limit < all.length ? String(from + limit) : null,
        unseen: all.filter((r) => !r.seen).length, corrections_unseen: all.filter((r) => !r.seen && r.outcome === "corrected").length,
      });
    },
  },
  {
    method: "POST", re: /^\/v1\/workers\/me\/feedback\/seen$/, run: (c) => {
      const wid = workerDep(c); const s = state();
      let upTo = Date.now();
      if (isObj(c.body) && c.body.up_to != null) {
        const t = Date.parse(String(c.body.up_to));
        if (Number.isNaN(t)) throw invalid("body.up_to: Input should be a valid datetime");
        upTo = t;
      }
      for (const r of s.work.get(wid) ?? []) if (r.upd <= upTo) r.seen = true;
      return json(200, { seen_at: new Date(upTo).toISOString(), unseen: myWork(s, wid).filter((r) => !r.seen).length });
    },
  },
  {
    method: "GET", re: /^\/v1\/workers\/me\/feedback\/([^/]+)$/, run: (c, [ref0]) => {
      const wid = workerDep(c); const ref = refDep(ref0);
      const r = (state().work.get(wid) ?? []).find((x) => x.task_ref === ref);
      // not the caller's task, or a practice task: 404 (never the gold answer, never another worker's task)
      if (!r || r.kind === "gold") throw corpusErr("NOT_FOUND", `task ${ref}`);
      return json(200, feedbackDetail(r));
    },
  },
  {
    method: "GET", re: /^\/v1\/workers\/me\/reviewer-calls$/, run: (c) => {
      const wid = workerDep(c); const s = state();
      const rec = s.calls.get(wid);
      if (getWorker(s, wid).status !== "reviewer" && !rec) throw corpusErr("WORKER_NOT_ALLOWED", "reviewers only");
      const r = rec ?? { calls: 0, upheld: 0, items: [] };
      const rate = r.calls ? r.upheld / r.calls : null;
      return json(200, {
        summary: {
          calls: r.calls, upheld: r.upheld, overturned: r.calls - r.upheld, upheld_rate: rate, last100_calls: r.calls,
          last100_upheld_rate: rate, below_threshold: r.calls >= 20 && rate !== null && rate < 0.85,
        },
        items: r.items.map((x) => ({
          task_ref: x.task_ref, decided_at: new Date(x.at).toISOString(), call: x.call, admin_choice: x.admin_choice, admin_note: x.admin_note,
        })),
        next_cursor: null,
      });
    },
  },

  {
    method: "GET", re: /^\/v1\/admin\/disputes$/, run: (c) => {
      adminDep(c);
      intQuery(c.url, "limit", 50, 1, 1000);
      const kind = c.url.searchParams.get("kind");
      if (kind !== null && !OK_DISPUTE_KIND.has(kind)) throw invalid("query.kind: Input should be a valid dispute kind");
      return json(200, []);   // FakeAdminService starts with no disputes and the dev app never adds any
    },
  },
  {
    method: "POST", re: /^\/v1\/admin\/disputes\/([^/]+)\/resolve$/, run: (c, [dref]) => {
      workerDep(c); adminDep(c); idemDep(c);
      const f = new Fields(c.body);
      f.oneOf("resolution", new Set(["approve", "reject", "accept_correction"]));
      f.optStr("note", 4000);
      f.done();
      throw corpusErr("NOT_FOUND", `dispute ${decodeURIComponent(dref)}`);   // no disputes are ever seeded
    },
  },
  {
    method: "POST", re: /^\/v1\/admin\/workers$/, run: (c) => {
      adminDep(c);
      const f = new Fields(c.body);
      const id = f.uuid("worker_id");
      f.str("display_name");
      f.oneOf("country", new Set(["US", "MX", "CO", "OTHER"]), "US");
      const status = f.oneOf<WorkerStatus>("status", OK_STATUS, "trial");
      f.done();
      const s = state();
      let w = s.workers.get(id);
      if (!w) {
        w = { worker_id: id, status, status_version: 1, flagged: false, trial_passes: 0, checks_passed: 0, checks_failed: 0 };
        s.workers.set(id, w);
      }
      return json(200, w);
    },
  },
  { method: "GET", re: /^\/v1\/admin\/routing$/, run: (c) => { adminDep(c); throw corpusErr("UNAVAILABLE", "routing info unavailable"); } },

  // ---- dev-only routes (not part of the contract; used by the e2e tests) ----
  {
    method: "POST", re: /^\/dev\/reset$/, run: () => {
      const s = state();
      s.fail = {}; s.log = []; s.leaseTtl = 600;
      seed(s);
      return json(200, { ok: true });
    },
  },
  {
    method: "POST", re: /^\/dev\/fail-next$/, run: (c) => {
      const n = intQuery(c.url, "n", 1);
      const op = c.url.searchParams.get("op") ?? "submit";
      state().fail[op] = n;
      return json(200, { op, n });
    },
  },
  {
    method: "POST", re: /^\/dev\/lease-ttl$/, run: (c) => {
      const seconds = intQuery(c.url, "seconds", 600);
      state().leaseTtl = seconds;
      return json(200, { seconds });
    },
  },
  {
    // "someone else took it": the task is leased to another worker with a new token (the late-submit refusal path)
    method: "POST", re: /^\/dev\/steal$/, run: (c) => {
      const s = state();
      const ref = c.url.searchParams.get("ref") ?? "";
      const hit = s.leased.get(ref);
      if (!hit) throw corpusErr("NOT_FOUND", `task ${ref}`);
      s.version += 1;
      s.leased.set(ref, { worker: "99999999-9999-4999-8999-999999999999", lease: { ...hit.lease, lease_token: s.version } });
      return json(200, { ok: true });
    },
  },
  { method: "GET", re: /^\/dev\/submissions$/, run: () => json(200, state().log) },
  {
    method: "GET", re: /^\/dev\/media\/sample\.webm$/, run: () =>
      new Response(sampleWebm() as BodyInit, { headers: { "content-type": "video/webm", "cache-control": "private, max-age=300" } }),
  },
  {
    method: "GET", re: /^\/dev\/media\/([^/]+)\.svg$/, run: (_c, [name]) =>
      new Response(mediaSvg(decodeURIComponent(name)), { headers: { "content-type": "image/svg+xml", "cache-control": "private, max-age=300" } }),
  },
];

export async function handleDemoRequest(req: Request): Promise<Response> {
  const url = new URL(req.url);
  let path = url.pathname.replace(/^\/api(?=\/|$)/, "") || "/";
  if (path.length > 1) path = path.replace(/\/+$/, "");
  const method = req.method.toUpperCase();

  try {
    const matches = routes.filter((r) => r.re.test(path));
    if (!matches.length) return json(404, { detail: "Not Found" });
    const route = matches.find((r) => r.method === method || (method === "HEAD" && r.method === "GET"));
    if (!route) return json(405, { detail: "Method Not Allowed" }, { Allow: matches.map((r) => r.method).join(", ") });

    // FastAPI reads the body first: unparseable JSON is a 422 before any header dependency runs.
    let body: unknown = undefined;
    if (method !== "GET" && method !== "HEAD") {
      const text = await req.text();
      if (text.trim()) {
        try { body = JSON.parse(text); } catch { throw invalid("body: JSON decode error"); }
      }
    }
    const params = (route.re.exec(path) ?? []).slice(1);
    const res = await route.run({ req, url, body, bodyPresent: body !== undefined }, params);
    if (res.status === 503 && !res.headers.has("retry-after")) res.headers.set("Retry-After", "1");
    return method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
  } catch (e) {
    if (e instanceof ApiError) return errResponse(e.status, e.code, e.message);
    console.error("demo api: unhandled error", e);
    return errResponse(500, "INTERNAL", "internal error");
  }
}

/*
 * Not reproduced / known differences vs dev/fake_api.py:
 *  - /metrics returns a stub, not Prometheus counters.
 *  - Media URLs are same-origin relative ("/api/dev/media/..."), not absolute http://127.0.0.1:16810/dev/media/...
 *  - Pydantic's exact 422 message texts (and its lax coercions beyond int-strings) are approximated.
 *  - The SVG label is XML-escaped (the fake interpolated the name raw).
 *  - No HTTP Range support for the webm (Starlette's plain Response had none either).
 *  - State is per serverless instance (see top comment); /dev/reset restores the seed on that instance.
 *  - Review fix scoring is a compact port of the comparers (bbox_iou, tags_jaccard, classify_exact) with the
 *    default thresholds; payload shape checks are approximate (the Python fake runs the real validators).
 */
