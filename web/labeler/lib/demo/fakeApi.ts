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
  width: number | null; height: number | null; duration_ms: number | null;
}
interface Lease {
  task_ref: string; kind: TaskKind; project_id: string; lease_token: number; expires_at: Date;
  asset: AssetView; schema_id: string; schema_version: number; label_under_review: Record<string, unknown> | null;
}
interface WorkerView {
  worker_id: string; status: WorkerStatus; status_version: number; flagged: boolean;
  trial_passes: number; checks_passed: number; checks_failed: number;
}
interface LogEntry { [k: string]: unknown }

interface State {
  queue: Lease[];
  leased: Map<string, { worker: string; lease: Lease }>;
  engineIdem: Map<string, { hash: string; result: unknown }>;   // submit + release share this (FakeTaskEngine.idem)
  reviewIdem: Map<string, { hash: string; result: unknown }>;
  workers: Map<string, WorkerView>;
  version: number;
  fail: Record<string, number>;
  log: LogEntry[];
  leaseTtl: number;
}

const PROJECT = "00000000-0000-4000-8000-000000000001";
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
    schema_version: l.schema_version, label_under_review: l.label_under_review,
  };
}

// ---------------------------------------------------------------------------- seed data

function makeAsset(mediaType: string, n: number, withMedia: boolean): AssetView {
  const video = mediaType === "video";
  const [width, height] = video ? [1280, 720] : n % 2 ? [1024, 768] : [800, 600];
  const url = !withMedia ? null : video ? `${MEDIA_BASE}/sample.webm` : `${MEDIA_BASE}/${mediaType}-${n}.svg`;
  return {
    asset_id: uuid(), media_type: mediaType, thumb_url: url, media_url: url, width, height,
    duration_ms: video ? 12_000 : null,
  };
}

function seed(s: State): void {
  s.queue = [];
  s.leased.clear();
  s.engineIdem.clear();
  s.reviewIdem.clear();
  s.workers.clear();
  for (const [id, status, counts] of WORKERS) {
    s.workers.set(id, {
      worker_id: id, status, status_version: 1, flagged: status === "flagged",
      trial_passes: counts.trial_passes ?? 0, checks_passed: counts.checks_passed ?? 0, checks_failed: counts.checks_failed ?? 0,
    });
  }
  const add = (kind: TaskKind, n: number, media = "image", withMedia = true, review: Record<string, unknown> | null = null) => {
    s.queue.push({
      task_ref: makeRef("t", n % 4096), kind, project_id: PROJECT, lease_token: 0, expires_at: new Date(),
      asset: makeAsset(media, n, withMedia), schema_id: "bbox", schema_version: 1, label_under_review: review,
    });
  };
  for (let i = 0; i < 40; i++) {
    add("label", i, "image", i % 3 !== 2);                         // every third: media missing (placeholder)
    if (i % 10 === 5) add("label", 100 + i, "video", i === 5 || i === 25);   // 2 playable, 2 missing
  }
  for (let i = 0; i < 40; i++) add("gold", 200 + i, "image", i % 2 === 0);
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
  const i = s.queue.findIndex((l) => kinds.includes(l.kind) && l.project_id === projectId);
  if (i < 0) return null;
  const [q] = s.queue.splice(i, 1);
  s.version += 1;
  const lease: Lease = { ...q, lease_token: s.version, expires_at: new Date(Date.now() + s.leaseTtl * 1000) };
  s.leased.set(lease.task_ref, { worker, lease });
  return lease;
}

function checkLease(s: State, worker: string, ref: string, token: number): Lease {
  const hit = s.leased.get(ref);
  if (!hit) throw corpusErr("NOT_FOUND", `task ${ref}`);
  if (hit.worker !== worker || hit.lease.lease_token !== token) throw corpusErr("LEASE_MISMATCH", "lease mismatch");
  if (hit.lease.expires_at.getTime() < Date.now()) throw corpusErr("LEASE_EXPIRED", "lease expired");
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
    const lease = checkLease(s, worker, ref, req.lease_token);
    if (req.payload.invalid) throw corpusErr("INVALID_PAYLOAD", "payload does not match schema");
    s.leased.delete(ref);
    const res = { label_id: uuid(), task_ref: lease.task_ref, next_state: "approved" };
    s.engineIdem.set(ik, { hash, result: res });
    return { res, replayed: false };
  })();
  s.log.push({ op: "submit", worker_id: worker, key, task_ref: ref, replayed: result.replayed, payload: req.payload });
  if (!result.replayed) bump(s, worker, kind === "gold" ? "trial_passes" : "checks_passed");
  return result;
}

function release(s: State, worker: string, ref: string, key: string, token: number): boolean {
  const hash = canon(["release", ref, { lease_token: token }]);
  const ik = `${worker}|${key}`;
  const hit = s.engineIdem.get(ik);
  if (hit) {
    if (hit.hash !== hash) throw corpusErr("IDEMPOTENCY_CONFLICT", "key reused with a different request");
    return true;
  }
  const lease = checkLease(s, worker, ref, token);
  s.leased.delete(ref);
  s.queue.push(lease);
  s.engineIdem.set(ik, { hash, result: null });
  return false;
}

function decide(s: State, reviewer: string, ref: string, key: string, req: { lease_token: number; decision: "approve" | "reject"; reason: string | null }) {
  maybeFail(s, "decide");
  const run = (): { res: unknown; replayed: boolean } => {
    const hash = canon(["decide", ref, req]);
    const ik = `${reviewer}|${key}`;
    const hit = s.reviewIdem.get(ik);
    if (hit) {
      if (hit.hash !== hash) throw corpusErr("IDEMPOTENCY_CONFLICT", "key reused with a different request");
      return { res: hit.result, replayed: true };
    }
    const lease = checkLease(s, reviewer, ref, req.lease_token);
    if (lease.kind !== "review" && lease.kind !== "recheck") throw corpusErr("INVALID_STATE", "not a review task");
    s.leased.delete(ref);
    const bucket = parseInt(ref.slice(1, 4), 16);
    const rejected = req.decision === "reject";
    const res = {
      review_id: uuid(), task_ref: ref, reviewed_task_ref: makeRef("t", bucket),
      reviewed_task_state: rejected ? "disputed" : "approved", dispute_ref: rejected ? makeRef("d", bucket) : null,
    };
    s.reviewIdem.set(ik, { hash, result: res });
    return { res, replayed: false };
  };
  const out = run();
  s.log.push({ op: "decide", worker_id: reviewer, key, task_ref: ref, replayed: out.replayed, decision: req.decision, reason: req.reason });
  return out;
}

// ---------------------------------------------------------------------------- request parsing / validation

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
      const req = { lease_token: f.int("lease_token"), decision: f.oneOf<"approve" | "reject">("decision", new Set(["approve", "reject"])), reason: f.optStr("reason", 2000) };
      f.done();
      const { res, replayed } = decide(state(), wid, ref, key, req);
      return json(200, res, replayHeaders(replayed));
    },
  },
  {
    method: "POST", re: /^\/v1\/tasks\/([^/]+)\/release$/, run: (c, [ref0]) => {
      const wid = workerDep(c); const key = idemDep(c); const ref = refDep(ref0);
      if (!isObj(c.body)) throw invalid("body: Input should be a valid dictionary");
      const token = c.body.lease_token;
      if (!isInt(token)) throw invalid("lease_token (integer) required");
      const replayed = release(state(), wid, ref, key, token);
      return json(200, { task_ref: ref, released: true }, replayHeaders(replayed));
    },
  },
  { method: "GET", re: /^\/v1\/workers\/me$/, run: (c) => json(200, getWorker(state(), workerDep(c))) },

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
      f.oneOf("resolution", new Set(["approve", "reject"]));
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
 */
