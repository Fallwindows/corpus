/**
 * Durable outbox for mutating API calls (submit / decide / release).
 *
 * Contract (openapi.yaml, behavior.md §4/§5/§11):
 *  - every mutating call carries an Idempotency-Key generated ONCE per user action;
 *  - the entry (key + exact body string) is persisted BEFORE the first attempt, and every retry
 *    resends the same key and byte-identical body (a different body under the same key would be
 *    IDEMPOTENCY_CONFLICT);
 *  - network failure / 5xx / 408 / 429 are retryable: back off (honouring Retry-After) and retry;
 *  - 2xx (including an Idempotent-Replay) and other 4xx are terminal: the entry is removed and the
 *    outcome reported.
 *
 * This module is pure logic over two injected ports (store, transport) so it can be unit tested
 * without a browser. `idbStore.ts` provides the IndexedDB store; `api.ts` the fetch transport.
 */

export type ActionKind = "submit" | "decide" | "release";

export interface OutboxEntry {
  key: string; // Idempotency-Key, also the primary key of the store
  workerId: string;
  kind: ActionKind;
  taskRef: string;
  path: string; // e.g. /v1/tasks/{ref}/submit (relative to the API base)
  body: string; // exact JSON string sent on every attempt
  createdAt: number;
  attempts: number;
  nextAttemptAt: number;
  lastError?: string;
}

export interface OutboxStore {
  put(e: OutboxEntry): Promise<void>;
  delete(key: string): Promise<void>;
  get(key: string): Promise<OutboxEntry | undefined>;
  all(): Promise<OutboxEntry[]>;
}

export type TransportResult =
  | { type: "ok"; status: number; body: unknown; replayed: boolean }
  | { type: "retry"; status?: number; retryAfterMs?: number; error: string }
  | { type: "fail"; status: number; code: string; message: string };

export type Transport = (e: OutboxEntry) => Promise<TransportResult>;

export type Outcome =
  | { type: "done"; entry: OutboxEntry; body: unknown; replayed: boolean; late: boolean }
  | { type: "queued"; entry: OutboxEntry; error: string }
  | { type: "failed"; entry: OutboxEntry; status: number; code: string; message: string };

export interface OutboxOptions {
  now?: () => number;
  random?: () => number;
  sleep?: (ms: number) => Promise<void>;
  /** inline attempts made by `send` before giving up to the background queue */
  inlineAttempts?: number;
  /** cap on how long `send` waits in total for inline retries */
  inlineBudgetMs?: number;
  baseDelayMs?: number;
  maxDelayMs?: number;
}

const DEFAULTS = {
  inlineAttempts: 3,
  inlineBudgetMs: 12_000,
  baseDelayMs: 1_000,
  maxDelayMs: 60_000,
};

/** Retry-After: delta-seconds or an HTTP date. Returns ms, or undefined. */
export function parseRetryAfter(v: string | null | undefined, now: number = Date.now()): number | undefined {
  if (!v) return undefined;
  const s = v.trim();
  if (/^\d+(\.\d+)?$/.test(s)) return Math.round(parseFloat(s) * 1000);
  const t = Date.parse(s);
  if (!Number.isNaN(t)) return Math.max(0, t - now);
  return undefined;
}

/** Exponential backoff with full jitter, floored by Retry-After. attempt is 1-based. */
export function backoffMs(attempt: number, retryAfterMs: number | undefined, opts: {
  baseDelayMs: number; maxDelayMs: number; random: () => number;
}): number {
  const exp = Math.min(opts.maxDelayMs, opts.baseDelayMs * 2 ** Math.max(0, attempt - 1));
  const jittered = Math.round(exp / 2 + (opts.random() * exp) / 2);
  return Math.min(opts.maxDelayMs, Math.max(retryAfterMs ?? 0, jittered));
}

/** Classify an HTTP status for the outbox. */
export function isRetryableStatus(status: number): boolean {
  return status >= 500 || status === 408 || status === 429;
}

/**
 * A submit the server accepted AFTER the lease ended (late submit, ui-stage plan). The only place that
 * knows which field says so; a late accept is a success, never an error.
 */
export function isLateAccepted(body: unknown): boolean {
  return !!body && typeof body === "object" && (body as { late?: unknown }).late === true;
}

type Listener = (o: Outcome) => void;

export class Outbox {
  private inFlight = new Set<string>();
  private listeners = new Set<Listener>();
  private changeListeners = new Set<() => void>();
  private o: Required<Omit<OutboxOptions, "now" | "random" | "sleep">> & {
    now: () => number; random: () => number; sleep: (ms: number) => Promise<void>;
  };

  constructor(private store: OutboxStore, private transport: Transport, opts: OutboxOptions = {}) {
    this.o = {
      ...DEFAULTS,
      now: Date.now,
      random: Math.random,
      sleep: (ms) => new Promise((r) => setTimeout(r, ms)),
      ...stripUndefined(opts),
    };
  }

  /** Background outcomes (entries that finished during flush(), not inline in send()). */
  onOutcome(l: Listener): () => void {
    this.listeners.add(l);
    return () => this.listeners.delete(l);
  }

  /** Fires whenever the pending set may have changed (for the pending-sync badge). */
  onChange(l: () => void): () => void {
    this.changeListeners.add(l);
    return () => this.changeListeners.delete(l);
  }

  async pending(workerId?: string): Promise<OutboxEntry[]> {
    const all = await this.store.all();
    return all
      .filter((e) => !workerId || e.workerId === workerId)
      .sort((a, b) => a.createdAt - b.createdAt);
  }

  /** Create a new entry for one user action. The key is generated here, once. */
  create(args: { workerId: string; kind: ActionKind; taskRef: string; path: string; body: unknown; key?: string }): OutboxEntry {
    return {
      key: args.key ?? newIdempotencyKey(),
      workerId: args.workerId,
      kind: args.kind,
      taskRef: args.taskRef,
      path: args.path,
      body: JSON.stringify(args.body),
      createdAt: this.o.now(),
      attempts: 0,
      nextAttemptAt: this.o.now(),
    };
  }

  /**
   * Persist then send. Retries inline a few times (honouring Retry-After) while the user waits;
   * if still not delivered the entry stays queued and `flush()` keeps retrying it with the same key.
   */
  async send(entry: OutboxEntry, hooks: { onRetry?: (e: OutboxEntry) => void } = {}): Promise<Outcome> {
    await this.store.put(entry);
    this.emitChange();
    const started = this.o.now();
    let current = entry;
    for (let i = 0; i < this.o.inlineAttempts; i++) {
      const r = await this.attempt(current);
      if (r.type !== "queued") return r;
      current = r.entry;
      // Offline (no status): don't keep the user waiting, hand it to the background queue.
      if (r.entry.lastError?.startsWith("network")) return r;
      const wait = current.nextAttemptAt - this.o.now();
      if (i === this.o.inlineAttempts - 1 || this.o.now() - started + wait > this.o.inlineBudgetMs) return r;
      hooks.onRetry?.(current);
      await this.o.sleep(Math.max(0, wait));
    }
    return { type: "queued", entry: current, error: current.lastError ?? "queued" };
  }

  /** Try every due entry once (in creation order). Safe to call concurrently. */
  async flush(opts: { force?: boolean } = {}): Promise<Outcome[]> {
    const due = (await this.pending()).filter((e) => opts.force || e.nextAttemptAt <= this.o.now());
    const out: Outcome[] = [];
    for (const e of due) {
      if (this.inFlight.has(e.key)) continue;
      const r = await this.attempt(e);
      if (r.type !== "queued") this.listeners.forEach((l) => l(r));
      out.push(r);
    }
    return out;
  }

  /** ms until the next queued entry is due (undefined when nothing is queued). */
  async nextDueIn(): Promise<number | undefined> {
    const all = await this.store.all();
    if (!all.length) return undefined;
    return Math.max(0, Math.min(...all.map((e) => e.nextAttemptAt)) - this.o.now());
  }

  private async attempt(entry: OutboxEntry): Promise<Outcome> {
    if (this.inFlight.has(entry.key)) return { type: "queued", entry, error: "in flight" };
    this.inFlight.add(entry.key);
    try {
      // Re-read: another tab/flush may have delivered it already.
      const stored = await this.store.get(entry.key);
      if (!stored) return { type: "queued", entry, error: "already handled" };
      let r: TransportResult;
      try {
        r = await this.transport(stored);
      } catch (err) {
        r = { type: "retry", error: `network: ${String(err)}` };
      }
      if (r.type === "ok") {
        await this.store.delete(stored.key);
        this.emitChange();
        return { type: "done", entry: stored, body: r.body, replayed: r.replayed, late: isLateAccepted(r.body) };
      }
      if (r.type === "fail") {
        await this.store.delete(stored.key);
        this.emitChange();
        return { type: "failed", entry: stored, status: r.status, code: r.code, message: r.message };
      }
      const attempts = stored.attempts + 1;
      const next: OutboxEntry = {
        ...stored,
        attempts,
        lastError: r.status ? `http ${r.status}: ${r.error}` : r.error.startsWith("network") ? r.error : `network: ${r.error}`,
        nextAttemptAt: this.o.now() + backoffMs(attempts, r.retryAfterMs, {
          baseDelayMs: this.o.baseDelayMs, maxDelayMs: this.o.maxDelayMs, random: this.o.random,
        }),
      };
      await this.store.put(next);
      this.emitChange();
      return { type: "queued", entry: next, error: next.lastError! };
    } finally {
      this.inFlight.delete(entry.key);
    }
  }

  private emitChange() {
    this.changeListeners.forEach((l) => l());
  }
}

export function newIdempotencyKey(): string {
  const c = (globalThis as { crypto?: Crypto }).crypto;
  if (c?.randomUUID) return c.randomUUID();
  const b = new Uint8Array(16);
  if (c?.getRandomValues) c.getRandomValues(b);
  else for (let i = 0; i < 16; i++) b[i] = Math.floor(Math.random() * 256);
  b[6] = (b[6] & 0x0f) | 0x40;
  b[8] = (b[8] & 0x3f) | 0x80;
  const h = Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

/** In-memory store (tests, and fallback when IndexedDB is unavailable, e.g. private mode). */
export class MemoryStore implements OutboxStore {
  private m = new Map<string, OutboxEntry>();
  async put(e: OutboxEntry) { this.m.set(e.key, { ...e }); }
  async delete(k: string) { this.m.delete(k); }
  async get(k: string) { const e = this.m.get(k); return e ? { ...e } : undefined; }
  async all() { return [...this.m.values()].map((e) => ({ ...e })); }
}

function stripUndefined<T extends object>(o: T): Partial<T> {
  return Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined)) as Partial<T>;
}
