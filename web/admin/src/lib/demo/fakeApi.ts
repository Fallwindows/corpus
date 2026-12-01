// Demo-mode Corpus API: a TypeScript port of dev/fake_api.py (which wraps corpus.api.app with the
// in-memory services from corpus.api.fakes). Used by src/app/api/[...path]/route.ts when
// CORPUS_API_URL is NOT set, so the dashboard runs on Vercel with no backend.
//
// STATE LIVES IN MODULE MEMORY (kept on globalThis so dev-mode module reloads share it). On a serverless
// platform every instance has its own copy and it resets on cold start / redeploy, so a resolved dispute
// may reappear. That is acceptable for a visual/testing demo; the real deployment uses the real API.

const N_BUCKETS = 4096;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const REF_RE = /^[td][0-9a-f]{35}$/;

const DISPUTE_KINDS = ["consensus_disagreement", "review_rejected", "recheck_failed", "gold_failed"] as const;
type DisputeKind = (typeof DISPUTE_KINDS)[number];
type WorkerStatus = "trial" | "trial_failed" | "standard" | "probation" | "flagged" | "reviewer" | "cut_off";

interface Dispute {
  dispute_ref: string;
  task_ref: string;
  kind: DisputeKind;
  asset_id: string;
  labeler_id: string | null;
  created_at: string;
  state: "open" | "resolved";
}
interface Worker {
  worker_id: string;
  status: WorkerStatus;
  status_version: number;
  flagged: boolean;
  trial_passes: number;
  checks_passed: number;
  checks_failed: number;
}
interface ResolveResult {
  dispute_ref: string;
  task_ref: string;
  task_state: "approved" | "rejected";
}
interface State {
  workers: Map<string, Worker>;
  disputes: Map<string, Dispute>; // insertion order == list order (as in the Python dict)
  idem: Map<string, { hash: string; result: ResolveResult }>; // key: `${adminId}|${idempotencyKey}`
  fail: number;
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

// [kind, labeler index, age in minutes]
const DISPUTES: [DisputeKind, number, number][] = [
  ["consensus_disagreement", 2, 60 * 52], ["review_rejected", 4, 60 * 30], ["recheck_failed", 7, 60 * 27],
  ["gold_failed", 1, 60 * 20], ["review_rejected", 5, 60 * 9 + 14], ["consensus_disagreement", 3, 60 * 6],
  ["recheck_failed", 7, 60 * 4 + 40], ["review_rejected", 4, 190], ["gold_failed", 0, 95],
  ["consensus_disagreement", 6, 44], ["review_rejected", 5, 21], ["recheck_failed", 7, 8],
  ["consensus_disagreement", 2, 3], ["gold_failed", 1, 1],
];

/** uuid.UUID(int=n) */
function uuidInt(n: number): string {
  const h = n.toString(16).padStart(32, "0");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}
/** corpus.common.ids._ref: prefix + 3 hex bucket + 32 hex uuid */
function mkRef(prefix: "t" | "d", bucket: number, uuid: string): string {
  return `${prefix}${bucket.toString(16).padStart(3, "0")}${uuid.replace(/-/g, "")}`;
}
/** pydantic-style UTC datetime: 2026-01-01T00:00:00.123456Z */
function isoMicros(d: Date): string {
  return d.toISOString().replace(/\.(\d{3})Z$/, ".$1000Z");
}

function seed(s: State): void {
  const now = Date.now();
  s.workers.clear();
  s.disputes.clear();
  s.idem.clear();
  const ids: string[] = [];
  WORKERS.forEach(([status, flagged, tp, ok, bad], i) => {
    const id = uuidInt(0xa11ce000 + i);
    ids.push(id);
    s.workers.set(id, {
      worker_id: id, status, status_version: 1 + i, flagged,
      trial_passes: tp, checks_passed: ok, checks_failed: bad,
    });
  });
  DISPUTES.forEach(([kind, who, mins], n) => {
    const bucket = (n * 37) % N_BUCKETS;
    const d: Dispute = {
      dispute_ref: mkRef("d", bucket, uuidInt(0xd15 + n)),
      task_ref: mkRef("t", bucket, uuidInt(0x7a5 + n)),
      kind,
      asset_id: uuidInt(0xa55e7 + n),
      labeler_id: ids[who],
      created_at: isoMicros(new Date(now - mins * 60_000)),
      state: "open",
    };
    s.disputes.set(d.dispute_ref, d);
  });
  s.fail = 0;
}

const g = globalThis as unknown as { __corpusDemoState?: State };
function state(): State {
  if (!g.__corpusDemoState) {
    g.__corpusDemoState = { workers: new Map(), disputes: new Map(), idem: new Map(), fail: 0 };
    seed(g.__corpusDemoState);
  }
  return g.__corpusDemoState;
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
    ["POST", /^\/v1\/admin\/disputes\/([^/]+)\/resolve$/, "resolve"],
    ["POST", /^\/v1\/admin\/workers$/, "createWorker"],
    ["GET", /^\/v1\/admin\/routing$/, "routing"],
    ["POST", /^\/__dev\/reset$/, "devReset"],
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
      return v ? json(200, v) : notFound(`worker ${w}`);
    }

    case "disputes": {
      const denied = adminDenied(req);
      if (denied) return denied;
      const limitRaw = url.searchParams.get("limit");
      let limit = 50;
      if (limitRaw !== null) {
        if (!/^[+-]?\d+$/.test(limitRaw)) return invalid("query.limit: Input should be a valid integer");
        limit = parseInt(limitRaw, 10);
        if (limit < 1) return invalid("query.limit: Input should be greater than or equal to 1");
        if (limit > 1000) return invalid("query.limit: Input should be less than or equal to 1000");
      }
      const kind = url.searchParams.get("kind");
      if (kind !== null && !(DISPUTE_KINDS as readonly string[]).includes(kind))
        return invalid("query.kind: Input should be 'consensus_disagreement', 'review_rejected', 'recheck_failed' or 'gold_failed'");
      const out = [...s.disputes.values()].filter((d) => d.state === "open" && (kind === null || d.kind === kind));
      return json(200, out.slice(0, limit));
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
      if (o.resolution !== "approve" && o.resolution !== "reject")
        return invalid("body.resolution: Input should be 'approve' or 'reject'");
      const note = o.note ?? null;
      if (note !== null && typeof note !== "string") return invalid("body.note: Input should be a valid string");
      if (note !== null && note.length > 4000) return invalid("body.note: String should have at most 4000 characters");
      // flaky_resolve: injected failure happens at the service call, i.e. after validation.
      if (s.fail > 0) {
        s.fail -= 1;
        return err(503, "UNAVAILABLE", "shard down (injected)");
      }
      const ref = params[0];
      const hash = JSON.stringify(["resolve", ref, o.resolution, note]);
      const hit = s.idem.get(`${w}|${k}`);
      if (hit) {
        if (hit.hash !== hash) return err(409, "IDEMPOTENCY_CONFLICT", "key reused with a different request");
        return json(200, hit.result, { "Idempotent-Replay": "true" });
      }
      const d = s.disputes.get(ref);
      if (!d) return notFound(`dispute ${ref}`);
      if (d.state !== "open") return err(409, "INVALID_STATE", "dispute already resolved");
      s.disputes.set(ref, { ...d, state: "resolved" });
      const result: ResolveResult = {
        dispute_ref: ref, task_ref: d.task_ref, task_state: o.resolution === "approve" ? "approved" : "rejected",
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
        w = { worker_id: id, status: (o.status as WorkerStatus) ?? "trial", status_version: 1, flagged: false,
              trial_passes: 0, checks_passed: 0, checks_failed: 0 };
        s.workers.set(id, w);
      }
      return json(200, w);
    }

    case "routing": {
      const denied = adminDenied(req);
      if (denied) return denied;
      return json(200, routingInfo());
    }

    // Dev-only routes (same as the Python fake, but under /api/__dev/*); used by the e2e suite.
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
