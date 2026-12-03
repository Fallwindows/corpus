// Demo-mode Rapid Resolve routes (the TypeScript twin of the contract in docs/contracts/openapi.yaml and
// behavior.md 6a): decision cards, hold, card resolve, bulk, resolve stats, dispute detail, resolved list.
// Same error codes as the contract: 403 WORKER_NOT_ALLOWED, 404 NOT_FOUND, 409 INVALID_STATE / IDEMPOTENCY_CONFLICT,
// 422 INVALID_PAYLOAD. State is shared by every browser talking to this process, so a second browser
// resolving the same card collides exactly like a second admin would (409).
import { callsFor, findChoice, type CardType, type ChoiceId, type Resolution } from "../rapid/decisions";
import type {
  BulkResult, DecisionCardData, DecisionResolveResult, DisputeDetail, DisputeViewFull, LabelerCard, ResolveStats,
} from "../rapid/types";
import type { DisputeKind } from "../api";
import { CARD_KIND, CARD_SPECS, DONE_SPECS, NAMES, REVIEWERS, buildCard, type CardSpec } from "./fakeFarm";

export const CARD_REF_RE = /^c[0-9a-f]{35}$/;
const CARD_TYPES: CardType[] = ["disagreement", "review_reject", "major_fix", "recheck_fail", "gold_fail"];
/** the "other admin" who resolved the seeded history and the audit card */
export const OTHER_ADMIN = "00000000-0000-4000-8000-0000000000a2";
const HOLD_MS = 60_000;

export interface DDispute extends DisputeViewFull {
  dispute_ref: string;
  state: "open" | "resolved";
  decision_ms?: number | null;
  reasons?: string[];
}
export interface FakeCard {
  data: DecisionCardData;
  /** labeler worker ids on this card (A's then B's) and reviewer ids: nobody here may resolve it (403) */
  labelerIds: string[];
  involved: Set<string>;
  audit: boolean;
  auditAnswers: Map<string, string>; // admin -> choice
}
interface WorkerLike {
  worker_id: string; status: LabelerCard["status"]; flagged: boolean; checks_passed: number; checks_failed: number;
}
export interface DecisionState {
  workers: Map<string, WorkerLike>;
  disputes: Map<string, DDispute>;
  idem: Map<string, { hash: string; result: unknown }>;
  corrected: Set<string>;
  flaggedGold: Set<string>;
  cards: Map<string, FakeCard>;
  holds: Map<string, { admin: string; until: number }>;
  log: { ms: number; shown: boolean; accepted: boolean }[];
  fail: number;
}

// ---- small HTTP helpers (same shapes as fakeApi.ts) -------------------------------------------------------
function json(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  const h = new Headers({ "content-type": "application/json", "cache-control": "no-store", ...headers });
  if (status === 503 && !h.has("retry-after")) h.set("Retry-After", "1");
  return new Response(JSON.stringify(body), { status, headers: h });
}
const err = (status: number, code: string, message: string) => json(status, { error: { code, message } });
const invalid = (m: string) => err(422, "INVALID_PAYLOAD", m);
const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);

function uuidInt(n: number): string {
  const h = n.toString(16).padStart(32, "0");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}
function mkRef(prefix: "t" | "d" | "c", bucket: number, uuid: string): string {
  return `${prefix}${bucket.toString(16).padStart(3, "0")}${uuid.replace(/-/g, "")}`;
}
function isoMicros(d: Date): string {
  return d.toISOString().replace(/\.(\d{3})Z$/, ".$1000Z");
}

// ---- seed ------------------------------------------------------------------------------------------------
/** Builds every card (open, audit and history) and its disputes. `workerIds[i]` is the i-th seeded worker. */
export function seedCards(s: DecisionState, workerIds: string[], now: number): void {
  s.disputes.clear();
  s.cards.clear();
  s.holds.clear();
  s.log = [];
  let dn = 0;
  const all: CardSpec[] = [...CARD_SPECS, ...DONE_SPECS];
  all.forEach((spec, ci) => {
    const bucket = (ci * 37) % 4096;
    const pair = spec.type === "disagreement";
    const created = isoMicros(new Date(now - spec.ageMin * 60_000));
    const nDisputes = pair ? 2 : 1;
    const dRefs: string[] = [];
    const tRefs: string[] = [];
    for (let k = 0; k < nDisputes; k++) {
      dRefs.push(mkRef("d", bucket, uuidInt(0xd15 + dn + k)));
      tRefs.push(mkRef("t", bucket, uuidInt(0x7a5 + dn + k)));
    }
    const cardRef = mkRef("c", bucket, uuidInt(0xc4d0 + ci));
    const ids = pair ? [workerIds[spec.labeler], workerIds[spec.labelerB ?? 0]] : [workerIds[spec.labeler]];
    const data = buildCard(spec, ci, cardRef, created, ids, dRefs, tRefs);
    const done = spec.audit || spec.done;
    dRefs.forEach((ref, k) => {
      const d: DDispute = {
        dispute_ref: ref, task_ref: tRefs[k], kind: CARD_KIND[spec.type], asset_id: data.asset.asset_id,
        labeler_id: ids[k] ?? ids[0], created_at: created, state: done ? "resolved" : "open",
        project_id: data.project.project_id, card_ref: cardRef,
      };
      if (done) {
        const choice = spec.done?.choice ?? "uphold";
        const call = callsFor(spec.type, choice, dRefs)?.[k];
        d.resolution = call?.resolution ?? "reject";
        d.resolved_by = OTHER_ADMIN;
        d.resolved_at = isoMicros(new Date(now - (spec.done?.minsAgo ?? 30) * 60_000));
        d.resolution_note = spec.done?.note ?? null;
        d.choice = choice;
        d.mode = spec.done?.mode ?? "rapid";
        d.decision_ms = 2300;
      }
      s.disputes.set(ref, d);
      if (spec.type === "major_fix") s.corrected.add(ref);
    });
    dn += nDisputes;
    const involved = new Set<string>(ids);
    if (data.review?.reviewer) involved.add(data.review.reviewer.worker_id);
    for (const l of data.labels) if (l.reviewer) involved.add(l.reviewer.worker_id);
    s.cards.set(cardRef, { data, labelerIds: ids, involved, audit: !!spec.audit, auditAnswers: new Map() });
  });
}

// ---- serving -----------------------------------------------------------------------------------------------
function workerCard(s: DecisionState, id: string, name: string): LabelerCard {
  const w = s.workers.get(id);
  const passed = w?.checks_passed ?? 0;
  const failed = w?.checks_failed ?? 0;
  let open = 0;
  for (const d of s.disputes.values()) if (d.state === "open" && d.labeler_id === id) open++;
  return {
    worker_id: id, display_name: name, status: w?.status ?? "standard", flagged: w?.flagged ?? false,
    agreement_rate: passed + failed > 0 ? Math.round((passed / (passed + failed)) * 100) / 100 : null,
    checks_passed: passed, checks_failed: failed, open_disputes: open, fails_this_week: Math.min(failed, 5),
  };
}

function cardState(s: DecisionState, c: FakeCard): "open" | "resolved" {
  return c.data.dispute_refs.some((r) => s.disputes.get(r)?.state === "open") ? "open" : "resolved";
}

/** The card as the API serves it: live worker cards, current state, resolution when resolved (never on audit cards). */
export function serveCard(s: DecisionState, c: FakeCard): DecisionCardData {
  const d = structuredClone(c.data);
  d.labels.forEach((l) => {
    if (l.worker) l.worker = workerCard(s, l.worker.worker_id, l.worker.display_name);
  });
  d.state = cardState(s, c);
  if (d.state === "resolved" && !c.audit) {
    const ds = d.dispute_refs.map((r) => s.disputes.get(r)!);
    const first = ds[0];
    d.resolution = {
      choice: first.choice ?? null, resolved_by: first.resolved_by ?? null,
      resolutions: Object.fromEntries(ds.map((x) => [x.dispute_ref, x.resolution ?? "reject"])),
      note: first.resolution_note ?? null, reasons: first.reasons ?? [], mode: first.mode ?? null, resolved_at: first.resolved_at ?? null,
    };
    d.suggestion = null;
  }
  return d;
}

function groupKey(c: FakeCard, order: string): string {
  if (order === "labeler") return c.labelerIds[0] ?? "";
  if (order === "class_pair") return c.data.class_pairs[0] ?? "~";
  return "";
}

function listCards(s: DecisionState, admin: string, url: URL): Response {
  const q = url.searchParams;
  const order = q.get("order") ?? "oldest";
  if (!["oldest", "labeler", "class_pair"].includes(order)) return invalid("query.order: Input should be 'oldest', 'labeler' or 'class_pair'");
  const kind = q.get("kind");
  if (kind !== null && !CARD_TYPES.includes(kind as CardType)) return invalid("query.kind: Input should be a card type");
  const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  for (const k of ["project_id", "labeler_id"]) {
    const v = q.get(k);
    if (v !== null && !UUID.test(v)) return invalid(`query.${k}: Input should be a valid UUID`);
  }
  const pair = q.get("class_pair");
  if (pair !== null && !/^[a-z0-9_-]+:[a-z0-9_-]+$/.test(pair)) return invalid("query.class_pair: expected 'calf:cow'");
  let limit = 20;
  const lr = q.get("limit");
  if (lr !== null) {
    if (!/^\d+$/.test(lr)) return invalid("query.limit: Input should be a valid integer");
    limit = parseInt(lr, 10);
    if (limit < 1 || limit > 50) return invalid("query.limit: Input should be between 1 and 50");
  }
  const exclude = new Set((q.get("exclude") ?? "").split(",").filter(Boolean));
  const now = Date.now();
  const labelerQ = q.get("labeler_id")?.toLowerCase();
  const projectQ = q.get("project_id")?.toLowerCase();
  const matches = (c: FakeCard) =>
    (kind === null || c.data.card_type === kind) && (!labelerQ || c.labelerIds.includes(labelerQ)) && (!projectQ || c.data.project.project_id === projectQ);

  const audits: FakeCard[] = [];
  const open: FakeCard[] = [];
  let queueSize = 0;
  for (const c of s.cards.values()) {
    if (c.involved.has(admin)) continue;
    if (c.audit) {
      const by = s.disputes.get(c.data.dispute_refs[0])?.resolved_by;
      if (by !== admin && !c.auditAnswers.has(admin) && matches(c) && !exclude.has(c.data.card_ref)) audits.push(c);
      continue;
    }
    if (cardState(s, c) !== "open" || !matches(c)) continue;
    queueSize++;
    if (exclude.has(c.data.card_ref)) continue;
    const h = s.holds.get(c.data.card_ref);
    if (h && h.admin !== admin && h.until > now) continue;
    if (pair !== null && !c.data.class_pairs.includes(pair)) continue;
    open.push(c);
  }
  const age = (a: FakeCard, b: FakeCard) => Date.parse(a.data.created_at) - Date.parse(b.data.created_at);
  open.sort(age);
  let ordered = open;
  if (order !== "oldest") {
    const groups = new Map<string, FakeCard[]>();
    for (const c of open) {
      const k = groupKey(c, order);
      groups.set(k, [...(groups.get(k) ?? []), c]);
    }
    const gs = [...groups.entries()].sort(([ka, a], [kb, b]) => (ka === "~") === (kb === "~") ? age(a[0], b[0]) : ka === "~" ? 1 : -1);
    ordered = gs.flatMap(([, v]) => v);
  }
  const cards = [...audits, ...ordered].slice(0, limit).map((c) => serveCard(s, c));
  return json(200, { cards, queue_size: queueSize });
}

function holdCard(s: DecisionState, admin: string, ref: string): Response {
  if (!CARD_REF_RE.test(ref) || !s.cards.has(ref)) return err(404, "NOT_FOUND", `card ${ref}`);
  const now = Date.now();
  const h = s.holds.get(ref);
  if (h && h.admin !== admin && h.until > now)
    return json(200, { card_ref: ref, held: false, held_by: h.admin, ttl_s: 60, best_effort: true, skipped: false });
  s.holds.set(ref, { admin, until: now + HOLD_MS });
  return json(200, { card_ref: ref, held: true, held_by: admin, ttl_s: 60, best_effort: true, skipped: false });
}

const taskState = (r: Resolution) => (r === "reject" ? "rejected" : "approved");

interface Parsed { audit: boolean; choice: ChoiceId; reasons: string[]; note: string | null; decision_ms: number | null; mode: "rapid" | "detail" | "bulk";
  shown: ChoiceId | null; accepted: boolean | null }

function parseResolve(o: unknown): Parsed | Response {
  if (!isObj(o)) return invalid("body: Input should be a valid dictionary");
  if (typeof o.choice !== "string") return invalid("body.choice: Input should be a valid choice");
  const reasons = o.reasons ?? [];
  if (!Array.isArray(reasons) || reasons.length > 9 || reasons.some((x) => typeof x !== "string"))
    return invalid("body.reasons: Input should be a list of at most 9 strings");
  const note = o.note ?? null;
  if (note !== null && (typeof note !== "string" || note.length > 4000)) return invalid("body.note: Input should be a string of at most 4000 characters");
  const ms = o.decision_ms ?? null;
  if (ms !== null && (typeof ms !== "number" || !Number.isInteger(ms) || ms < 0 || ms > 86_400_000)) return invalid("body.decision_ms: Input should be a valid integer");
  const mode = o.mode ?? "rapid";
  if (mode !== "rapid" && mode !== "detail" && mode !== "bulk") return invalid("body.mode: Input should be 'rapid', 'detail' or 'bulk'");
  const shown = (o.suggestion_shown ?? null) as ChoiceId | null;
  const accepted = (o.suggestion_accepted ?? null) as boolean | null;
  if (shown !== null && typeof shown !== "string") return invalid("body.suggestion_shown: Input should be a valid choice");
  if (accepted !== null && typeof accepted !== "boolean") return invalid("body.suggestion_accepted: Input should be a valid boolean");
  const audit = o.audit ?? false;
  if (typeof audit !== "boolean") return invalid("body.audit: Input should be a valid boolean");
  return { audit, choice: o.choice as ChoiceId, reasons: reasons as string[], note: note as string | null, decision_ms: ms as number | null, mode, shown, accepted };
}

/** Applies a choice to every open dispute behind the card. The caller has already validated everything. */
function applyChoice(s: DecisionState, admin: string, c: FakeCard, p: Parsed): DecisionResolveResult {
  const type = c.data.card_type;
  const calls = callsFor(type, p.choice, c.data.dispute_refs)!;
  const results = calls.map((call) => {
    const d = s.disputes.get(call.dispute_ref)!;
    d.state = "resolved";
    d.resolution = call.resolution;
    d.resolved_by = admin;
    d.resolved_at = isoMicros(new Date());
    d.resolution_note = p.note;
    d.choice = p.choice;
    d.mode = p.mode;
    d.decision_ms = p.decision_ms;
    d.reasons = p.reasons;
    if (call.gold_wrong) s.flaggedGold.add(d.asset_id);
    return { dispute_ref: d.dispute_ref, task_ref: d.task_ref, task_state: taskState(call.resolution) };
  });
  if (p.decision_ms !== null && p.mode === "rapid") s.log.push({ ms: p.decision_ms, shown: p.shown !== null, accepted: p.accepted === true });
  return { card_ref: c.data.card_ref, choice: p.choice, results, audit_recorded: false };
}

/** Validation + ownership + state for one card; returns a Response on refusal. */
function checkResolve(s: DecisionState, admin: string, c: FakeCard, p: Parsed): Response | null {
  const type = c.data.card_type;
  const def = findChoice(type, p.choice);
  if (!def) return invalid(`choice ${p.choice} does not fit a ${type} card`);
  if (def.noteRequired && !(p.note ?? "").trim()) return invalid(`a note is required for ${p.choice}`);
  if (c.involved.has(admin)) return err(403, "WORKER_NOT_ALLOWED", "you are the labeler or reviewer on this card");
  return null;
}

function resolveCard(s: DecisionState, admin: string, key: string, ref: string, body: unknown): Response {
  const p = parseResolve(body);
  if (p instanceof Response) return p;
  if (s.fail > 0) { s.fail -= 1; return err(503, "UNAVAILABLE", "shard down (injected)"); }
  const hash = JSON.stringify(["card", ref, p.choice, p.note, p.reasons, p.audit]);
  const hit = s.idem.get(`${admin}|${key}`);
  if (hit) {
    if (hit.hash !== hash) return err(409, "IDEMPOTENCY_CONFLICT", "key reused with a different request");
    return json(200, hit.result, { "Idempotent-Replay": "true" });
  }
  const c = CARD_REF_RE.test(ref) ? s.cards.get(ref) : undefined;
  if (!c) return err(404, "NOT_FOUND", `card ${ref}`);
  const bad = checkResolve(s, admin, c, p);
  if (bad) return bad;
  let result: DecisionResolveResult;
  if (p.audit && !c.audit) return err(409, "INVALID_STATE", "no open audit for this card");
  if (p.audit) {
    // blind second look: only the answer is recorded
    c.auditAnswers.set(admin, p.choice);
    result = { card_ref: ref, choice: p.choice, results: [], audit_recorded: true };
  } else {
    if (cardState(s, c) !== "open") return err(409, "INVALID_STATE", "card already resolved");
    result = applyChoice(s, admin, c, p);
  }
  s.idem.set(`${admin}|${key}`, { hash, result });
  return json(200, result);
}

/** Open cards a bulk filter matches, oldest first (cards involving the caller are excluded, holds are not honoured). */
function bulkCandidates(s: DecisionState, admin: string, kind: CardType, f: Record<string, unknown>): FakeCard[] {
  const pair = typeof f.class_pair === "string" ? f.class_pair : null;
  return [...s.cards.values()].filter((c) =>
    !c.audit && !c.involved.has(admin) && c.data.card_type === kind && cardState(s, c) === "open"
    && (!f.labeler_id || c.labelerIds.includes(String(f.labeler_id).toLowerCase()))
    && (!f.project_id || c.data.project.project_id === String(f.project_id).toLowerCase())
    && (pair === null || c.data.class_pairs.includes(pair)))
    .sort((a, b) => Date.parse(a.data.created_at) - Date.parse(b.data.created_at));
}

/** dry_run: the exact count (at most 201), `capped` over 200, and the first 6 cards; nothing is written. */
function bulkDryRun(s: DecisionState, admin: string, kind: CardType, choice: string, f: Record<string, unknown>): Response {
  void choice;
  const cands = bulkCandidates(s, admin, kind, f);
  const result: BulkResult = {
    count: Math.min(cands.length, BULK_CAP + 1), resolved: 0, replayed: 0, failed: 0, items: [], dry_run: true,
    capped: cands.length > BULK_CAP, preview: cands.slice(0, 6).map((c) => serveCard(s, c)),
  };
  return json(200, result);
}

const BULK_CAP = 200;

function bulkResolve(s: DecisionState, admin: string, key: string | null, body: unknown): Response {
  if (!isObj(body) || !isObj(body.filter)) return invalid("body.filter: Field required");
  const f = body.filter;
  if (typeof f.kind !== "string" || !CARD_TYPES.includes(f.kind as CardType)) return invalid("body.filter.kind: Input should be a card type");
  const kind = f.kind as CardType;
  for (const k of ["project_id", "labeler_id"]) {
    if (f[k] !== undefined && f[k] !== null && !(typeof f[k] === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(f[k] as string))) return invalid(`body.filter.${k}: Input should be a valid UUID`);
  }
  if (f.class_pair !== undefined && f.class_pair !== null && !(typeof f.class_pair === "string" && /^[a-z0-9_-]+:[a-z0-9_-]+$/.test(f.class_pair))) return invalid("body.filter.class_pair: expected 'calf:cow'");
  const choice = body.choice;
  if (typeof choice !== "string" || !findChoice(kind, choice)) return invalid(`choice ${String(choice)} does not fit a ${kind} card`);
  if (kind === "disagreement" && choice !== "both_fine" && choice !== "both_wrong") return invalid("disagreement cards accept only both_fine and both_wrong in bulk");
  if (body.dry_run !== undefined && typeof body.dry_run !== "boolean") return invalid("body.dry_run: Input should be a valid boolean");
  if (body.dry_run === true) return bulkDryRun(s, admin, kind, choice, f);
  if (key === null) return invalid("missing Idempotency-Key header");
  if (typeof body.note !== "string" || !body.note.trim() || body.note.length > 4000) return invalid("body.note: a note is required");
  const expected = body.expected_count;
  if (typeof expected !== "number" || !Number.isInteger(expected) || expected < 1 || expected > BULK_CAP) return invalid("body.expected_count: Input should be between 1 and 200");
  const hash = JSON.stringify(["bulk", f, choice, body.note, expected]);
  const hit = s.idem.get(`${admin}|${key}`);
  if (hit) {
    if (hit.hash !== hash) return err(409, "IDEMPOTENCY_CONFLICT", "key reused with a different request");
    return json(200, hit.result, { "Idempotent-Replay": "true" });
  }
  const cands = bulkCandidates(s, admin, kind, f);
  if (cands.length !== expected) return err(409, "INVALID_STATE", `bulk count is ${cands.length}, expected ${expected}`);
  const items: BulkResult["items"] = cands.map((c) => {
    const p: Parsed = { audit: false, choice: choice as ChoiceId, reasons: [], note: body.note as string, decision_ms: null, mode: "bulk", shown: null, accepted: null };
    applyChoice(s, admin, c, p);
    return { card_ref: c.data.card_ref, status: "resolved" as const };
  });
  const result: BulkResult = { count: cands.length, resolved: items.length, replayed: 0, failed: 0, items };
  s.idem.set(`${admin}|${key}`, { hash, result });
  return json(200, result);
}

/** Dev only (POST /__dev/flood {n, kind}): clone an open one-dispute card n times, so a group can pass the bulk cap of 200. */
export function floodCards(s: DecisionState, kind: CardType, n: number): number {
  const base = [...s.cards.values()].find((c) => !c.audit && c.data.card_type === kind && c.data.dispute_refs.length === 1 && cardState(s, c) === "open");
  if (!base) return 0;
  const baseDispute = s.disputes.get(base.data.dispute_refs[0])!;
  const start = s.cards.size;
  for (let i = 0; i < n; i++) {
    const bucket = (start + i) % 4096;
    const ref = mkRef("c", bucket, uuidInt(0xf100d0 + start + i));
    const dRef = mkRef("d", bucket, uuidInt(0xf1d150 + start + i));
    const tRef = mkRef("t", bucket, uuidInt(0xf17a50 + start + i));
    const data = structuredClone(base.data);
    data.card_ref = ref; data.dispute_refs = [dRef];
    data.labels.forEach((l) => { if (l.dispute_ref) { l.dispute_ref = dRef; l.task_ref = tRef; } });
    s.disputes.set(dRef, { ...baseDispute, dispute_ref: dRef, task_ref: tRef, card_ref: ref, state: "open" });
    s.cards.set(ref, { data, labelerIds: [...base.labelerIds], involved: new Set(base.involved), audit: false, auditAnswers: new Map() });
  }
  return n;
}

function resolveStats(s: DecisionState): ResolveStats {
  const queue: Record<string, number> = {};
  let total = 0;
  for (const c of s.cards.values()) {
    if (c.audit || cardState(s, c) !== "open") continue;
    queue[c.data.card_type] = (queue[c.data.card_type] ?? 0) + 1;
    total++;
  }
  queue.total = total;
  const ms = [2300, 3100, 1900, 4200, ...s.log.map((l) => l.ms)].sort((a, b) => a - b);
  const shown = 12 + s.log.filter((l) => l.shown).length;
  const acc = 9 + s.log.filter((l) => l.accepted).length;
  const made = 20 + s.log.filter((l) => l.shown).length; // the server's own suggestion on every resolved card, shown or hidden
  const matched = 17 + s.log.filter((l) => l.accepted).length;
  return {
    window_days: 7, resolved_cards: 38 + s.log.length, median_decision_ms: ms[Math.floor(ms.length / 2)], queue,
    suggestions_shown: shown, suggestions_accepted: acc, suggestion_acceptance: Math.round((acc / shown) * 1000) / 1000,
    suggestions_made: made, suggestions_matched: matched, suggestion_accuracy: Math.round((matched / made) * 1000) / 1000,
    suggestion_accuracy_hidden: 0.8,
    audits_settled: 14, audits_agreed: 13, admin_agreement_rate: 0.9286, audits_open: 1, recent_audit_disagreements: [],
    reviewers: REVIEWERS.map((r, i) => ({
      worker_id: r.id, display_name: r.name, calls: 140 - i * 40, upheld: 121 - i * 45, overturned: 19 + i * 5,
      upheld_rate: [0.8643, 0.8125, 0.78][i], last100_calls: Math.min(100, 140 - i * 40), last100_upheld_rate: [0.88, 0.8125, 0.78][i], flagged: i > 0,
    })),
  };
}

const disputeView = (d: DDispute): DisputeViewFull => {
  const { decision_ms: _m, reasons: _r, ...v } = d; // eslint-disable-line @typescript-eslint/no-unused-vars
  return v;
};

// ---- the routes this file owns -----------------------------------------------------------------------------
export const DECISION_ROUTES: [string, RegExp, string][] = [
  ["GET", /^\/v1\/admin\/decisions$/, "decisions"],
  ["POST", /^\/v1\/admin\/decisions\/bulk$/, "bulk"],
  ["POST", /^\/v1\/admin\/decisions\/([^/]+)\/hold$/, "hold"],
  ["POST", /^\/v1\/admin\/decisions\/([^/]+)\/resolve$/, "resolveCard"],
  ["GET", /^\/v1\/admin\/stats\/resolve$/, "statsResolve"],
  ["GET", /^\/v1\/admin\/disputes\/([^/]+)$/, "disputeDetail"],
];

export async function handleDecisionRoute(
  name: string, req: Request, s: DecisionState, params: string[], admin: string,
  helpers: { idemKey: (r: Request) => string | Response; readBody: (r: Request) => Promise<{ ok: true; body: unknown } | { ok: false; res: Response }> },
): Promise<Response> {
  const url = new URL(req.url);
  switch (name) {
    case "decisions": return listCards(s, admin, url);
    case "hold": return holdCard(s, admin, params[0]);
    case "resolveCard": {
      const k = helpers.idemKey(req);
      if (k instanceof Response) return k;
      const b = await helpers.readBody(req);
      if (!b.ok) return b.res;
      return resolveCard(s, admin, k, params[0], b.body);
    }
    case "bulk": {
      const b = await helpers.readBody(req);
      if (!b.ok) return b.res;
      const dry = isObj(b.body) && b.body.dry_run === true;
      const k = dry ? null : helpers.idemKey(req);
      if (k instanceof Response) return k;
      return bulkResolve(s, admin, k, b.body);
    }
    case "statsResolve": return json(200, resolveStats(s));
    case "disputeDetail": {
      const d = s.disputes.get(params[0]);
      if (!d) return err(404, "NOT_FOUND", `dispute ${params[0]}`);
      const c = s.cards.get(d.card_ref ?? "");
      if (!c) return err(404, "NOT_FOUND", `dispute ${params[0]}`);
      const body: DisputeDetail = { dispute: disputeView(d), card: serveCard(s, c) };
      return json(200, body);
    }
  }
  return json(404, { detail: "Not Found" });
}

/** GET /v1/admin/disputes: open (array, oldest first) or resolved (newest first, keyset page). */
export function listDisputes(s: DecisionState, url: URL): Response {
  const q = url.searchParams;
  const state = q.get("state") ?? "open";
  if (state !== "open" && state !== "resolved") return invalid("query.state: Input should be 'open' or 'resolved'");
  const kinds: DisputeKind[] = ["consensus_disagreement", "review_rejected", "recheck_failed", "gold_failed"];
  const kind = q.get("kind");
  if (kind !== null && !kinds.includes(kind as DisputeKind))
    return invalid("query.kind: Input should be 'consensus_disagreement', 'review_rejected', 'recheck_failed' or 'gold_failed'");
  let limit = 50;
  const lr = q.get("limit");
  if (lr !== null) {
    if (!/^[+-]?\d+$/.test(lr)) return invalid("query.limit: Input should be a valid integer");
    limit = parseInt(lr, 10);
    if (limit < 1) return invalid("query.limit: Input should be greater than or equal to 1");
    if (limit > 1000) return invalid("query.limit: Input should be less than or equal to 1000");
  }
  const cursor = q.get("cursor");
  const rows = [...s.disputes.values()].filter((d) => d.state === state && (kind === null || d.kind === kind));
  if (state === "open") {
    if (cursor !== null) return invalid("query.cursor: only valid with state=resolved");
    rows.sort((a, b) => Date.parse(a.created_at) - Date.parse(b.created_at));
    return json(200, rows.slice(0, limit).map(disputeView));
  }
  rows.sort((a, b) => Date.parse(b.resolved_at ?? "") - Date.parse(a.resolved_at ?? "") || (a.dispute_ref < b.dispute_ref ? -1 : 1));
  let start = 0;
  if (cursor !== null) {
    const n = /^o(\d+)$/.exec(cursor);
    if (!n) return invalid("query.cursor: not a valid cursor");
    start = parseInt(n[1], 10);
  }
  const items = rows.slice(start, start + limit).map(disputeView);
  const next = start + limit < rows.length ? `o${start + limit}` : null;
  return json(200, { items, next_cursor: next });
}

export { NAMES };
