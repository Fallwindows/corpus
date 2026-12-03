// Demo-mode Corpus API: a TypeScript port of dev/fake_api.py (which wraps corpus.api.app with the
// in-memory services from corpus.api.fakes). Used by src/app/api/[...path]/route.ts when
// CORPUS_API_URL is NOT set, so the dashboard runs on Vercel with no backend.
//
// STATE LIVES IN MODULE MEMORY (kept on globalThis so dev-mode module reloads share it). On a serverless
// platform every instance has its own copy and it resets on cold start / redeploy, so a resolved dispute
// may reappear. That is acceptable for a visual/testing demo; the real deployment uses the real API.

import type { Country } from "./../workers";
import type { CardType } from "../rapid/decisions";
import { applyAction, buildWorker, detail as workerDetail, historyPage, listWorkers, seedWorkers, type FW } from "./fakeWorkers";
import { buildProgress, resetProgress } from "./fakeProgress";
import { EXPORT_ROUTES, handleExportRoute, resetExports } from "./fakeExports";
import {
  DECISION_ROUTES, floodCards, handleDecisionRoute, listDisputes, seedCards, type DDispute, type DecisionState, type FakeCard,
} from "./fakeDecisions";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const REF_RE = /^[td][0-9a-f]{35}$/;

type WorkerStatus = "trial" | "trial_failed" | "standard" | "probation" | "flagged" | "reviewer" | "cut_off";

type Worker = FW;
interface ResolveResult {
  dispute_ref: string;
  task_ref: string;
  task_state: "approved" | "rejected";
}
interface State {
  workers: Map<string, Worker>;
  disputes: Map<string, DDispute>; // insertion order == list order (as in the Python dict)
  idem: Map<string, { hash: string; result: unknown }>; // key: `${adminId}|${idempotencyKey}`
  fail: number;
  /** disputes carrying a reviewer's correction (a major fix): the only ones accept_correction takes */
  corrected: Set<string>;
  /** assets whose gold answer an admin ruled wrong (gold_wrong) */
  flaggedGold: Set<string>;
  projects: Map<string, DemoProject>;
  /** class ids named by labels, per project (stands in for the shard scan behind 409 CLASS_IN_USE) */
  usedClasses: Map<string, Set<string>>;
  /** Rapid Resolve (fakeDecisions.ts) */
  cards: Map<string, FakeCard>;
  holds: DecisionState["holds"];
  log: DecisionState["log"];
}

// ---- seed (identical to dev/fake_api.py) -----------------------------------------------------------------

// [status, flagged, trial_passes, checks_passed, checks_failed]
const WORKERS: [WorkerStatus, boolean, number, number, number][] = [
  ["trial", false, 37, 0, 0],
  ["trial_failed", false, 12, 0, 1],
  ["standard", false, 100, 143, 2],
  ["standard", false, 100, 96, 1],
  ["probation", false, 100, 58, 3],
  ["flagged", true, 100, 211, 6],
  ["reviewer", false, 100, 912, 4],
  ["cut_off", true, 100, 74, 9],
];

// Demo projects (decisions.md #42), the same two the labeler demo serves; the admin project routes
// (decisions.md #51) start from this data.
export interface DemoProjectClass { id: string; label_en: string; label_es: string; color: string }
export interface DemoProject {
  project_id: string; name: string; schema_id: string; schema_version: number; status: "draft" | "active" | "archived";
  multi_label: boolean; config_version: number; vendor: string | null; instructions_md: string;
  classes: DemoProjectClass[]; class_examples: Record<string, { positive: string[]; negative: string[] }>;
  double_label_rate: number; spot_check_rate: number; trial_size: number; comparer: string;
  comparer_params: Record<string, number>; lease_seconds: number; updated_at?: string | null;
}
export const DEMO_PROJECTS: DemoProject[] = [
  {
    project_id: "00000000-0000-4000-8000-000000000001", name: "Pasture counts", schema_id: "bbox", schema_version: 1,
    status: "active", multi_label: false, config_version: 1, vendor: "Demo vendor", class_examples: {},
    classes: [
      { id: "cow", label_en: "Cow", label_es: "Vaca", color: "#1f6feb" },
      { id: "calf", label_en: "Calf", label_es: "Becerro", color: "#e4572e" },
    ],
    instructions_md: "Draw one box around **each** animal you can see. Calves are under a year old.",
    double_label_rate: 0.1, spot_check_rate: 0.1, trial_size: 100, comparer: "bbox_iou",
    comparer_params: { iou_min: 0.9 }, lease_seconds: 600,
  },
  {
    project_id: "00000000-0000-4000-8000-000000000002", name: "Herd health tags", schema_id: "classify", schema_version: 2,
    status: "active", multi_label: true, config_version: 1, vendor: "Demo vendor", class_examples: {},
    classes: [
      { id: "healthy", label_en: "Healthy", label_es: "Sano", color: "#2e9e5b" },
      { id: "lame", label_en: "Lame", label_es: "Cojo", color: "#d1495b" },
      { id: "thin", label_en: "Thin", label_es: "Flaco", color: "#edae49" },
      { id: "injured", label_en: "Injured", label_es: "Herido", color: "#8e44ad" },
    ],
    instructions_md: "Tag **every** condition you can see on the animal. Pick at least one tag.",
    double_label_rate: 0.1, spot_check_rate: 0.1, trial_size: 20, comparer: "tags_jaccard",
    comparer_params: { jaccard_min: 0.8 }, lease_seconds: 600,
  },
];

/** uuid.UUID(int=n) */
function uuidInt(n: number): string {
  const h = n.toString(16).padStart(32, "0");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}
/** pydantic-style UTC datetime: 2026-01-01T00:00:00.123456Z */
function isoMicros(d: Date): string {
  return d.toISOString().replace(/\.(\d{3})Z$/, ".$1000Z");
}

function seed(s: State): void {
  const now = Date.now();
  s.workers.clear();
  s.idem.clear();
  s.corrected.clear();
  s.flaggedGold.clear();
  const ids: string[] = [];
  for (const w of seedWorkers(WORKERS, now)) { s.workers.set(w.worker_id, w); ids.push(w.worker_id); }
  seedCards(s as unknown as DecisionState, ids.slice(0, 8), now);
  s.fail = 0;
  resetProgress();
  resetExports(now);
  s.projects.clear();
  s.usedClasses.clear();
  for (const p of DEMO_PROJECTS) {
    s.projects.set(p.project_id, structuredClone({ ...p, updated_at: isoMicros(new Date(now)) }));
    s.usedClasses.set(p.project_id, new Set(p.classes.slice(0, 2).map((c) => c.id)));
  }
}

const g = globalThis as unknown as { __corpusDemoState?: State };
function state(): State {
  if (!g.__corpusDemoState) {
    g.__corpusDemoState = {
      workers: new Map(), disputes: new Map(), idem: new Map(), fail: 0, corrected: new Set(),
      flaggedGold: new Set(), projects: new Map(), usedClasses: new Map(), cards: new Map(), holds: new Map(), log: [],
    };
    seed(g.__corpusDemoState);
  }
  return g.__corpusDemoState;
}

const gu = globalThis as unknown as { __corpusDemoUploads?: Map<string, { type: string; bytes: ArrayBuffer }> };
function uploads() {
  return (gu.__corpusDemoUploads ??= new Map());
}

function statusView(w: Worker) {
  return { worker_id: w.worker_id, status: w.status, status_version: w.status_version, flagged: w.flagged, trial_passes: w.trial_passes,
           checks_passed: w.checks_passed, checks_failed: w.checks_failed };
}

function routingInfo() {
  const counts = [1100, 1024, 1024, 948];
  return {
    routing_version: 7,
    shards: counts.map((c, i) => ({ shard_id: `shard-${i}`, state: i < 3 ? "active" : "draining", buckets: c })),
    migrations_in_flight: [
      { migration_id: uuidInt(0xbeef), bucket: 3071, source_shard: "shard-3", target_shard: "shard-0", phase: "copying" },
    ],
  };
}

// ---- HTTP layer ------------------------------------------------------------------------------------------

function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  const h = new Headers({ "content-type": "application/json", "cache-control": "no-store", ...headers });
  if (status === 503 && !h.has("retry-after")) h.set("Retry-After", "1"); // every 503 carries Retry-After
  return new Response(JSON.stringify(body), { status, headers: h });
}
const err = (status: number, code: string, message: string) => json(status, { error: { code, message } });
const badRequest = (m: string) => err(400, "BAD_REQUEST", m);
const invalid = (m: string) => err(422, "INVALID_PAYLOAD", m);
const notFound = (m: string) => err(404, "NOT_FOUND", m);

/** worker_id_dep: 400 on a missing/non-UUID X-Worker-Id. Returns the id or a Response. */
function workerId(req: Request): string | Response {
  const raw = req.headers.get("x-worker-id");
  if (!raw) return badRequest("missing X-Worker-Id header");
  if (!UUID_RE.test(raw)) return badRequest("X-Worker-Id must be a UUID");
  return raw.toLowerCase(); // Python str(UUID) is lowercase hyphenated
}
const adminDenied = (req: Request): Response | null =>
  req.headers.get("x-admin") === "1" ? null : err(403, "WORKER_NOT_ALLOWED", "admin only");
function idemKey(req: Request): string | Response {
  const k = req.headers.get("idempotency-key");
  if (!k) return badRequest("missing Idempotency-Key header");
  if (k.length < 1 || k.length > 128) return badRequest("Idempotency-Key must be 1..128 characters");
  return k;
}

async function readBody(req: Request): Promise<{ ok: true; body: unknown } | { ok: false; res: Response }> {
  const text = await req.text();
  if (!text) return { ok: false, res: invalid("body: Field required") };
  try {
    return { ok: true, body: JSON.parse(text) };
  } catch {
    return { ok: false, res: invalid("body: JSON decode error") };
  }
}

function match(method: string, path: string): { name: string; params: string[] } | "405" | null {
  const routes: [string, RegExp, string][] = [
    ["GET", /^\/healthz$/, "healthz"],
    ["GET", /^\/readyz$/, "readyz"],
    ["GET", /^\/metrics$/, "metrics"],
    ["POST", /^\/v1\/tasks\/claim$/, "claim"],
    ["POST", /^\/v1\/tasks\/([^/]+)\/submit$/, "submit"],
    ["POST", /^\/v1\/reviews\/([^/]+)\/decide$/, "decide"],
    ["POST", /^\/v1\/tasks\/([^/]+)\/release$/, "release"],
    ["GET", /^\/v1\/workers\/me$/, "me"],
    ["GET", /^\/v1\/admin\/disputes$/, "disputes"],
    ...DECISION_ROUTES,
    ["GET", /^\/v1\/admin\/progress$/, "progress"],
    ...EXPORT_ROUTES,
    ["POST", /^\/v1\/admin\/disputes\/([^/]+)\/resolve$/, "resolve"],
    ["POST", /^\/v1\/admin\/workers$/, "createWorker"],
    ["GET", /^\/v1\/admin\/workers$/, "listWorkers"],
    ["GET", /^\/v1\/admin\/workers\/([^/]+)$/, "workerDetail"],
    ["GET", /^\/v1\/admin\/workers\/([^/]+)\/history$/, "workerHistory"],
    ["POST", /^\/v1\/admin\/workers\/([^/]+)\/status$/, "workerStatus"],
    ["GET", /^\/v1\/admin\/routing$/, "routing"],
    ["POST", /^\/v1\/admin\/projects$/, "createProject"],
    ["GET", /^\/v1\/admin\/projects$/, "listProjects"],
    ["GET", /^\/v1\/admin\/projects\/([^/]+)$/, "getProject"],
    ["PATCH", /^\/v1\/admin\/projects\/([^/]+)$/, "patchProject"],
    ["POST", /^\/v1\/admin\/projects\/([^/]+)\/gold-uploads$/, "goldUpload"],
    ["POST", /^\/v1\/admin\/projects\/([^/]+)\/class-examples$/, "classExample"],
    ["PUT", /^\/__dev\/uploads\/.+$/, "devUpload"],
    ["GET", /^\/__dev\/uploads\/.+$/, "devUploadGet"],
    ["POST", /^\/__dev\/reset$/, "devReset"],
    ["POST", /^\/__dev\/flood$/, "devFlood"],
    ["POST", /^\/__dev\/fail_next$/, "devFailNext"],
  ];
  let pathMatched = false;
  for (const [m, re, name] of routes) {
    const r = re.exec(path);
    if (!r) continue;
    if (m === method || (method === "HEAD" && m === "GET")) return { name, params: r.slice(1).map(decodeURIComponent) };
    pathMatched = true;
  }
  return pathMatched ? "405" : null;
}

/** Handle one request. `path` is the part after /api (e.g. "/v1/admin/disputes"). */
export async function handleDemoApi(req: Request, path: string): Promise<Response> {
  const s = state();
  const url = new URL(req.url);
  const m = match(req.method, path);
  if (m === null) return json(404, { detail: "Not Found" });
  if (m === "405") return json(405, { detail: "Method Not Allowed" });
  const { name, params } = m;

  switch (name) {
    case "healthz":
      return json(200, { status: "ok" });
    case "readyz":
      return json(200, { status: "ready" });
    case "metrics":
      return new Response("# demo mode: no metrics\n", { headers: { "content-type": "text/plain; version=0.0.4" } });

    case "claim": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const b = await readBody(req);
      if (!b.ok) return b.res;
      const o = b.body as Record<string, unknown> | null;
      if (!o || typeof o !== "object" || typeof o.project_id !== "string" || !UUID_RE.test(o.project_id))
        return invalid("body.project_id: Input should be a valid UUID");
      if (o.role !== undefined && !["labeler", "reviewer"].includes(String(o.role)))
        return invalid("body.role: Input should be 'labeler' or 'reviewer'");
      return new Response(null, { status: 204 }); // the fake task queue is empty
    }
    case "submit":
    case "decide":
    case "release": {
      // Fake engine has no leased tasks: after header/ref/body checks every task is unknown -> 404.
      const w = workerId(req);
      if (w instanceof Response) return w;
      const k = idemKey(req);
      if (k instanceof Response) return k;
      if (!REF_RE.test(params[0]) || !params[0].startsWith("t")) return notFound(`task ${params[0]}`);
      const b = await readBody(req);
      if (!b.ok) return b.res;
      const o = b.body as Record<string, unknown> | null;
      if (!o || typeof o !== "object" || typeof o.lease_token !== "number" || !Number.isInteger(o.lease_token))
        return invalid("body.lease_token: Input should be a valid integer");
      return notFound(`task ${params[0]}`);
    }

    case "me": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const v = s.workers.get(w);
      return v ? json(200, statusView(v)) : notFound(`worker ${w}`);
    }

    case "disputes": {
      const denied = adminDenied(req);
      if (denied) return denied;
      return listDisputes(s as unknown as DecisionState, url);
    }

    case "decisions":
    case "hold":
    case "resolveCard":
    case "bulk":
    case "statsResolve":
    case "disputeDetail": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const denied = adminDenied(req);
      if (denied) return denied;
      return handleDecisionRoute(name, req, s as unknown as DecisionState, params, w, { idemKey, readBody });
    }

    case "progress": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const denied = adminDenied(req);
      if (denied) return denied;
      const dr = url.searchParams.get("days");
      if (dr !== null && (!/^\d+$/.test(dr) || +dr < 1 || +dr > 90)) return invalid("query.days: Input should be between 1 and 90");
      const pid = url.searchParams.get("project_id");
      if (pid !== null && !UUID_RE.test(pid)) return invalid("query.project_id: Input should be a valid UUID");
      if (s.fail > 0) { s.fail -= 1; return err(503, "UNAVAILABLE", "shard down (injected)"); }
      return json(200, buildProgress(dr === null ? 14 : +dr, pid?.toLowerCase() ?? null));
    }

    case "exportCreate":
    case "exportList":
    case "exportGet": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const denied = adminDenied(req);
      if (denied) return denied;
      return handleExportRoute(name, req, params, w, { idemKey, readBody });
    }

    case "resolve": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const denied = adminDenied(req);
      if (denied) return denied;
      const k = idemKey(req);
      if (k instanceof Response) return k;
      const b = await readBody(req);
      if (!b.ok) return b.res;
      const o = b.body as Record<string, unknown> | null;
      if (!o || typeof o !== "object" || Array.isArray(o)) return invalid("body: Input should be a valid dictionary");
      if (o.resolution !== "approve" && o.resolution !== "reject" && o.resolution !== "accept_correction")
        return invalid("body.resolution: Input should be 'approve', 'reject' or 'accept_correction'");
      const note = o.note ?? null;
      if (note !== null && typeof note !== "string") return invalid("body.note: Input should be a valid string");
      if (note !== null && note.length > 4000) return invalid("body.note: String should have at most 4000 characters");
      const goldWrong = o.gold_wrong ?? false;
      if (typeof goldWrong !== "boolean") return invalid("body.gold_wrong: Input should be a valid boolean");
      // flaky_resolve: injected failure happens at the service call, i.e. after validation.
      if (s.fail > 0) {
        s.fail -= 1;
        return err(503, "UNAVAILABLE", "shard down (injected)");
      }
      const ref = params[0];
      const hash = JSON.stringify(["resolve", ref, o.resolution, note, goldWrong]);
      const hit = s.idem.get(`${w}|${k}`);
      if (hit) {
        if (hit.hash !== hash) return err(409, "IDEMPOTENCY_CONFLICT", "key reused with a different request");
        return json(200, hit.result, { "Idempotent-Replay": "true" });
      }
      const d = s.disputes.get(ref);
      if (!d) return notFound(`dispute ${ref}`);
      const card = s.cards.get(d.card_ref ?? "");
      if (card?.involved.has(w)) return err(403, "WORKER_NOT_ALLOWED", "you are the labeler or reviewer on this dispute");
      if (d.state !== "open") return err(409, "INVALID_STATE", "dispute already resolved");
      if (goldWrong && (o.resolution !== "approve" || d.kind !== "gold_failed"))
        return invalid("gold_wrong is only valid with resolution 'approve' on a gold_failed dispute");
      if (o.resolution === "accept_correction" && !s.corrected.has(ref))
        return invalid("accept_correction needs a dispute that carries a reviewer's correction (a major fix)");
      if (goldWrong) s.flaggedGold.add(d.asset_id);
      s.disputes.set(ref, {
        ...d, state: "resolved", resolution: o.resolution as "approve" | "reject" | "accept_correction", resolved_by: w,
        resolved_at: isoMicros(new Date()), resolution_note: note as string | null, choice: null, mode: "detail",
      });
      const result: ResolveResult = {
        dispute_ref: ref, task_ref: d.task_ref, task_state: o.resolution === "reject" ? "rejected" : "approved",
      };
      s.idem.set(`${w}|${k}`, { hash, result });
      return json(200, result);
    }

    case "createWorker": {
      const denied = adminDenied(req);
      if (denied) return denied;
      const b = await readBody(req);
      if (!b.ok) return b.res;
      const o = b.body as Record<string, unknown> | null;
      if (!o || typeof o !== "object" || typeof o.worker_id !== "string" || !UUID_RE.test(o.worker_id))
        return invalid("body.worker_id: Input should be a valid UUID");
      if (typeof o.display_name !== "string") return invalid("body.display_name: Input should be a valid string");
      if (o.country !== undefined && !["US", "MX", "CO", "OTHER"].includes(String(o.country)))
        return invalid("body.country: Input should be 'US', 'MX', 'CO' or 'OTHER'");
      const statuses = ["trial", "trial_failed", "standard", "probation", "flagged", "reviewer", "cut_off"];
      if (o.status !== undefined && !statuses.includes(o.status as WorkerStatus))
        return invalid("body.status: Input should be a valid worker status");
      const id = o.worker_id.toLowerCase();
      let w = s.workers.get(id);
      if (!w) {
        w = buildWorker(s.workers.size, id, (o.status as WorkerStatus) ?? "trial", false, 0, 0, 0, o.display_name as string, (o.country as Country) ?? "US", Date.now());
        s.workers.set(id, w);
      }
      return json(200, statusView(w));
    }

    case "listWorkers":
    case "workerDetail":
    case "workerHistory":
    case "workerStatus": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const denied = adminDenied(req);
      if (denied) return denied;
      const now = Date.now();
      const fail = (e: { status: number; code: string; message: string }) => err(e.status, e.code, e.message);
      if (name === "listWorkers") {
        const r = listWorkers(s.workers.values(), url.searchParams, now);
        return r.ok ? json(200, r.body) : fail(r.err);
      }
      const id = params[0].toLowerCase();
      const target = UUID_RE.test(id) ? s.workers.get(id) : undefined;
      if (!target) return notFound(`worker ${params[0]}`);
      const open = () => { let n = 0; for (const d of s.disputes.values()) if (d.state === "open" && d.labeler_id === id) n++; return n; };
      if (name === "workerDetail") return json(200, workerDetail(target, now, open()));
      if (name === "workerHistory") {
        const r = historyPage(target, url.searchParams, now);
        return r.ok ? json(200, r.body) : fail(r.err);
      }
      const k = idemKey(req);
      if (k instanceof Response) return k;
      const b = await readBody(req);
      if (!b.ok) return b.res;
      const o = b.body as Record<string, unknown> | null;
      if (!o || typeof o !== "object" || Array.isArray(o)) return invalid("body: Input should be a valid dictionary");
      if (s.fail > 0) { s.fail -= 1; return err(503, "UNAVAILABLE", "shard down (injected)"); }
      const hash = JSON.stringify(["workerStatus", id, o.action, o.expected_status_version, o.note, o.clear_flag ?? false]);
      const hit = s.idem.get(`${w}|${k}`);
      if (hit) {
        if (hit.hash !== hash) return err(409, "IDEMPOTENCY_CONFLICT", "key reused with a different request");
        return json(200, hit.result, { "Idempotent-Replay": "true" });
      }
      const r = applyAction(target, w, o, now);
      if (!r.ok) return fail(r.err);
      s.idem.set(`${w}|${k}`, { hash, result: r.result });
      return json(200, r.result);
    }

    case "routing": {
      const denied = adminDenied(req);
      if (denied) return denied;
      return json(200, routingInfo());
    }

    // ---- admin projects (decisions.md #51; same rules as corpus/api/fakes.FakeProjectService) ----
    case "createProject": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const denied = adminDenied(req);
      if (denied) return denied;
      const k = idemKey(req);
      if (k instanceof Response) return k;
      const b = await readBody(req);
      if (!b.ok) return b.res;
      return createProject(s, w, k, b.body);
    }
    case "listProjects": {
      const denied = adminDenied(req);
      if (denied) return denied;
      const st = url.searchParams.get("status");
      if (st !== null && !["draft", "active", "archived"].includes(st))
        return invalid("status must be draft, active or archived");
      return json(200, [...s.projects.values()].filter((p) => st === null || p.status === st));
    }
    case "getProject": {
      const denied = adminDenied(req);
      if (denied) return denied;
      const p = s.projects.get(params[0].toLowerCase());
      return p ? json(200, p) : notFound(`project ${params[0]}`);
    }
    case "patchProject": {
      const w = workerId(req);
      if (w instanceof Response) return w;
      const denied = adminDenied(req);
      if (denied) return denied;
      const b = await readBody(req);
      if (!b.ok) return b.res;
      return patchProject(s, params[0].toLowerCase(), b.body);
    }
    case "goldUpload":
    case "classExample": {
      const denied = adminDenied(req);
      if (denied) return denied;
      const p = s.projects.get(params[0].toLowerCase());
      if (!p) return notFound(`project ${params[0]}`);
      const b = await readBody(req);
      if (!b.ok) return b.res;
      return name === "goldUpload" ? goldUpload(p, b.body) : classExample(s, p, b.body);
    }

    // Dev-only routes (same as the Python fake, but under /api/__dev/*); used by the e2e suite.
    case "devUpload": {  // demo sink for presigned PUTs: small files are kept so the admin can show thumbnails
      const buf = await req.arrayBuffer();
      const store = uploads();
      if (buf.byteLength <= 2_000_000) {
        store.set(path, { type: req.headers.get("content-type") || "application/octet-stream", bytes: buf });
        while (store.size > 64) store.delete(store.keys().next().value as string);
      }
      return new Response(null, { status: 200 });
    }
    case "devUploadGet": {
      const hit = uploads().get(path);
      return hit ? new Response(hit.bytes, { headers: { "content-type": hit.type, "cache-control": "no-store" } }) : notFound("upload");
    }
    case "devFlood": {
      const b = await readBody(req);
      const o = b.ok && isObj(b.body) ? b.body : {};
      const n = typeof o.n === "number" ? Math.max(0, Math.min(500, Math.trunc(o.n))) : 0;
      return json(200, { added: floodCards(s as unknown as DecisionState, (o.kind as CardType) ?? "review_reject", n) });
    }
    case "devReset":
      seed(s);
      return json(200, { ok: true });
    case "devFailNext": {
      let n = 1;
      try {
        const body = (await req.json()) as { n?: unknown };
        if (body && body.n !== undefined) n = Math.trunc(Number(body.n));
      } catch {
        return json(500, { error: { code: "INTERNAL", message: "internal error" } });
      }
      if (!Number.isFinite(n)) return json(500, { error: { code: "INTERNAL", message: "internal error" } });
      s.fail = n;
      return json(200, { fail: s.fail });
    }
  }
  return json(404, { detail: "Not Found" });
}

// ---- project handlers --------------------------------------------------------------------------------------

const SCHEMA_COMPARER: Record<string, string> = {
  "bbox@1": "bbox_iou", "classify@1": "classify_exact", "classify@2": "tags_jaccard",
  "segment@1": "segment_overlap", "freeform@1": "freeform_exact",
};
const HEX_COLOR = /^#[0-9a-fA-F]{6}$/;
const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);

function checkClasses(v: unknown): DemoProjectClass[] | string {
  if (!Array.isArray(v)) return "classes must be a list";
  const ids = new Set<string>();
  for (const c of v) {
    if (!isObj(c) || typeof c.id !== "string" || !c.id || typeof c.label_en !== "string" || !c.label_en
        || typeof c.label_es !== "string" || !c.label_es || typeof c.color !== "string" || !HEX_COLOR.test(c.color))
      return "each class needs id, label_en, label_es and a #rrggbb color";
    if (ids.has(c.id)) return "project class ids must be unique";
    ids.add(c.id);
  }
  return v as DemoProjectClass[];
}

/** uuid5-like stable id per (admin, key) so a retried create returns the same project. */
function derivedId(admin: string, key: string): string {
  let h1 = 0x811c9dc5, h2 = 0x01000193;
  for (const ch of `${admin}:${key}`) { h1 = Math.imul(h1 ^ ch.charCodeAt(0), 16777619); h2 = Math.imul(h2 + ch.charCodeAt(0), 2246822519); }
  const hex = ((h1 >>> 0).toString(16).padStart(8, "0") + (h2 >>> 0).toString(16).padStart(8, "0")).repeat(2);
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-5${hex.slice(13, 16)}-8${hex.slice(17, 20)}-${hex.slice(20, 32)}`;
}

const CREATE_FIELDS = new Set(["project_id", "name", "schema_id", "schema_version", "comparer", "comparer_params",
  "double_label_rate", "spot_check_rate", "trial_size", "lease_seconds", "classes", "instructions_md", "multi_label",
  "status", "vendor"]);

function createProject(s: State, admin: string, key: string, body: unknown): Response {
  if (!isObj(body)) return invalid("body: Input should be a valid dictionary");
  const extra = Object.keys(body).filter((k) => !CREATE_FIELDS.has(k));
  if (extra.length) return invalid(`body.${extra[0]}: Extra inputs are not permitted`);
  if (typeof body.name !== "string" || !body.name) return invalid("body.name: Field required");
  const schema = `${body.schema_id}@${body.schema_version}`;
  const comparer = SCHEMA_COMPARER[schema];
  if (!comparer) return invalid(`unknown task schema ${schema}`);
  if (body.comparer !== undefined && body.comparer !== null && body.comparer !== comparer)
    return invalid(`${schema} projects are scored with ${comparer}`);
  const classes = checkClasses(body.classes ?? []);
  if (typeof classes === "string") return invalid(classes);
  const multi = typeof body.multi_label === "boolean" ? body.multi_label : schema === "classify@2";
  if (schema === "classify@1" && multi) return invalid("classify@1 is single-choice: multi_label must be false");
  if (schema === "classify@2" && !multi) return invalid("classify@2 is multi-tag: multi_label must be true");
  if (multi && body.schema_id !== "classify") return invalid("multi_label applies to classification projects only");
  const status = body.status ?? "draft";
  if (status !== "draft" && status !== "active") return invalid("body.status: Input should be 'draft' or 'active'");
  const id = typeof body.project_id === "string" && UUID_RE.test(body.project_id) ? body.project_id.toLowerCase() : derivedId(admin, key);
  const old = s.projects.get(id);
  if (old) {
    if (old.name !== body.name || old.schema_id !== body.schema_id || old.schema_version !== body.schema_version)
      return err(409, "IDEMPOTENCY_CONFLICT", `project ${id} already exists with a different definition`);
    return json(200, old, { "Idempotent-Replay": "true" });
  }
  const num = (v: unknown, d: number) => (typeof v === "number" ? v : d);
  const p: DemoProject = {
    project_id: id, name: body.name, schema_id: String(body.schema_id), schema_version: Number(body.schema_version),
    status, multi_label: multi, config_version: 1, vendor: typeof body.vendor === "string" ? body.vendor : null,
    instructions_md: typeof body.instructions_md === "string" ? body.instructions_md : "", classes, class_examples: {},
    double_label_rate: num(body.double_label_rate, 0.1), spot_check_rate: num(body.spot_check_rate, 0.1),
    trial_size: num(body.trial_size, 100), comparer, comparer_params: isObj(body.comparer_params) ? body.comparer_params as Record<string, number> : {},
    lease_seconds: num(body.lease_seconds, 600), updated_at: isoMicros(new Date()),
  };
  s.projects.set(id, p);
  s.usedClasses.set(id, new Set());
  return json(200, p);
}

const PATCH_FIELDS = new Set(["expected_config_version", "name", "instructions_md", "classes", "class_examples",
  "double_label_rate", "spot_check_rate", "trial_size", "lease_seconds", "comparer_params", "status", "vendor",
  "schema_id", "schema_version", "comparer", "multi_label"]);

function patchProject(s: State, id: string, body: unknown): Response {
  const cur = s.projects.get(id);
  if (!cur) return notFound(`project ${id}`);
  if (!isObj(body)) return invalid("body: Input should be a valid dictionary");
  const extra = Object.keys(body).filter((k) => !PATCH_FIELDS.has(k));
  if (extra.length) return invalid(`body.${extra[0]}: Extra inputs are not permitted`);
  for (const f of ["schema_id", "schema_version", "comparer", "multi_label"] as const) {
    if (body[f] !== undefined && body[f] !== null && body[f] !== cur[f]) return invalid(`${f} cannot change after a project is created`);
  }
  const next: DemoProject = structuredClone(cur);
  for (const f of ["name", "instructions_md", "double_label_rate", "spot_check_rate", "trial_size", "lease_seconds",
                   "comparer_params", "status", "vendor", "classes", "class_examples"] as const) {
    if (!(f in body)) continue;
    if (body[f] === null && f !== "vendor") return invalid(`${f} may not be null`);
    (next as unknown as Record<string, unknown>)[f] = structuredClone(body[f]);
  }
  if (next.status !== "draft" && next.status !== "active" && next.status !== "archived") return invalid("body.status: Input should be 'draft', 'active' or 'archived'");
  const classes = checkClasses(next.classes);
  if (typeof classes === "string") return invalid(classes);
  const strip = (p: DemoProject) => JSON.stringify({ ...p, config_version: 0, updated_at: null });
  if (strip(next) === strip(cur)) return json(200, cur);
  if (typeof body.expected_config_version === "number" && body.expected_config_version !== cur.config_version)
    return err(409, "INVALID_STATE", `project config_version is ${cur.config_version}, not ${body.expected_config_version} (edited meanwhile)`);
  if (next.status === "draft" && cur.status !== "draft") return err(409, "INVALID_STATE", "a project cannot go back to draft");
  if (next.trial_size !== cur.trial_size && cur.status !== "draft")
    return err(409, "INVALID_STATE", "trial_size can change only while the project is a draft");
  if ("class_examples" in body) {
    for (const [cid, ex] of Object.entries(next.class_examples)) {
      const old = cur.class_examples[cid] ?? { positive: [], negative: [] };
      const sub = (a: string[] = [], b: string[]) => a.every((x) => b.includes(x));
      if (!sub(ex.positive, old.positive) || !sub(ex.negative, old.negative))
        return invalid("class example images are added through POST /v1/admin/projects/{id}/class-examples");
    }
  }
  const kept = new Set(next.classes.map((c) => c.id));
  for (const c of cur.classes) {
    if (!kept.has(c.id) && s.usedClasses.get(id)?.has(c.id))
      return err(409, "CLASS_IN_USE", `class '${c.id}' is used by labels of this project and cannot be removed (rename it instead)`);
  }
  next.class_examples = Object.fromEntries(Object.entries(next.class_examples).filter(([c]) => kept.has(c)));
  next.config_version = cur.config_version + 1;
  next.updated_at = isoMicros(new Date());
  s.projects.set(id, next);
  return json(200, next);
}

function ticket(key: string, bucket: string, headers: Record<string, string>) {
  return {
    key, upload_url: `/api/__dev/uploads/${bucket}/${key}?demo=1`, method: "PUT", headers,
    expires_at: isoMicros(new Date(Date.now() + 15 * 60_000)),
  };
}

function goldUpload(p: DemoProject, body: unknown): Response {
  if (!isObj(body)) return invalid("body: Input should be a valid dictionary");
  if (typeof body.sha256 !== "string" || !/^[0-9a-f]{64}$/.test(body.sha256)) return invalid("body.sha256: lowercase hex sha256 required");
  if (typeof body.filename !== "string" || typeof body.content_type !== "string") return invalid("body.filename / body.content_type required");
  if (!isObj(body.gold_answer)) return invalid("body.gold_answer: Input should be a valid dictionary");
  const allowed = new Set(p.classes.map((c) => c.id));
  const ga = body.gold_answer;
  const named = p.schema_id === "bbox" ? (Array.isArray(ga.boxes) ? ga.boxes.map((b) => (isObj(b) ? b.cls : undefined)) : null)
    : p.schema_id === "classify" ? (p.schema_version === 2 ? (Array.isArray(ga.tags) ? ga.tags : null) : ("cls" in ga ? [ga.cls] : null))
    : [];
  if (named === null) return invalid(`${p.schema_id}@${p.schema_version} gold answer does not match the schema`);
  for (const c of named) if (allowed.size && (typeof c !== "string" || !allowed.has(c))) return invalid(`${JSON.stringify(c)} is not a class of this project`);
  const ext = /\.([A-Za-z0-9]{1,8})$/.exec(body.filename)?.[1]?.toLowerCase();
  const key = `gold/${p.project_id}/${body.sha256}${ext ? `.${ext}` : ""}`;
  return json(200, ticket(key, "drop", {
    "Content-Type": body.content_type, "x-amz-meta-sha256": body.sha256, "x-amz-meta-project_id": p.project_id,
  }));
}

function classExample(s: State, p: DemoProject, body: unknown): Response {
  if (!isObj(body)) return invalid("body: Input should be a valid dictionary");
  const { class_id: cid, kind, content_type: ct } = body;
  if (kind !== "positive" && kind !== "negative") return invalid("body.kind: Input should be 'positive' or 'negative'");
  if (ct !== "image/jpeg" && ct !== "image/png" && ct !== "image/webp") return invalid("body.content_type: image/jpeg, image/png or image/webp");
  if (typeof cid !== "string" || !p.classes.some((c) => c.id === cid)) return invalid(`${JSON.stringify(cid)} is not a class of this project`);
  const ex = p.class_examples[cid] ?? { positive: [], negative: [] };
  if (ex[kind].length >= 3) return err(409, "INVALID_STATE", `class '${cid}' already has 3 ${kind} examples; remove one first`);
  const key = `class-examples/${p.project_id}/${crypto.randomUUID().replace(/-/g, "")}.${ct.split("/")[1]}`;
  const next: DemoProject = structuredClone(p);
  next.class_examples[cid] = { ...ex, [kind]: [...ex[kind], key] };
  next.config_version += 1;
  next.updated_at = isoMicros(new Date());
  s.projects.set(p.project_id, next);
  return json(200, { ...ticket(key, "media", { "Content-Type": ct }), class_id: cid, kind, config_version: next.config_version });
}

