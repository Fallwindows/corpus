// Optimistic resolve with a 5-second undo (docs/plans/ui-stage.md, "Making it fast", point 2).
// A choice is pushed here the moment it is made; the resolve call is sent only when its window closes.
// Undo inside the window sends nothing. The Idempotency-Key is created at push time and travels with the
// decision, so every retry of the send reuses it. Pure timers, no React: unit-tested with fake timers.

export const UNDO_MS = 5000;

export interface Pending<T> {
  /** Idempotency-Key, created when the admin chose; reused on every retry */
  key: string;
  payload: T;
  chosenAt: number;
  /** when the window closes (ms epoch) */
  closesAt: number;
}

export interface UndoWindowOpts<T> {
  /** `flushed`: sent early because the admin is leaving the page */
  send: (p: Pending<T>, flushed: boolean) => void;
  makeKey?: () => string;
  windowMs?: number;
  now?: () => number;
  /** called whenever the set of pending decisions changes */
  onChange?: (pending: Pending<T>[]) => void;
}

export class UndoWindow<T> {
  private items: { p: Pending<T>; timer: ReturnType<typeof setTimeout> }[] = [];
  private readonly windowMs: number;
  private readonly now: () => number;
  private readonly makeKey: () => string;

  constructor(private readonly opts: UndoWindowOpts<T>) {
    this.windowMs = opts.windowMs ?? UNDO_MS;
    this.now = opts.now ?? Date.now;
    this.makeKey = opts.makeKey ?? (() => globalThis.crypto.randomUUID());
  }

  push(payload: T): Pending<T> {
    const t = this.now();
    const p: Pending<T> = { key: this.makeKey(), payload, chosenAt: t, closesAt: t + this.windowMs };
    const timer = setTimeout(() => this.close(p), this.windowMs);
    this.items.push({ p, timer });
    this.changed();
    return p;
  }

  /** Undo the most recent decision whose window is still open. Nothing is sent. */
  undo(): Pending<T> | null {
    const it = this.items.pop();
    if (!it) return null;
    clearTimeout(it.timer);
    this.changed();
    return it.p;
  }

  /** The decision Z would undo, if any. */
  latest(): Pending<T> | null {
    return this.items.length ? this.items[this.items.length - 1].p : null;
  }

  pending(): Pending<T>[] {
    return this.items.map((i) => i.p);
  }

  /** Send everything still pending right now (the admin is leaving the page). */
  flush(): void {
    const all = this.items;
    this.items = [];
    for (const it of all) {
      clearTimeout(it.timer);
      this.opts.send(it.p, true);
    }
    if (all.length) this.changed();
  }

  /** Drop timers without sending (tests / hard teardown). */
  dispose(): void {
    for (const it of this.items) clearTimeout(it.timer);
    this.items = [];
  }

  private close(p: Pending<T>): void {
    const i = this.items.findIndex((x) => x.p === p);
    if (i < 0) return; // undone meanwhile
    this.items.splice(i, 1);
    this.changed();
    this.opts.send(p, false);
  }

  private changed(): void {
    this.opts.onChange?.(this.pending());
  }
}
