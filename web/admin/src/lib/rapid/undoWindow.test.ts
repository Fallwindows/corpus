import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { UNDO_MS, UndoWindow, type Pending } from "./undoWindow";

let sent: Pending<string>[];
let n: number;
function make() {
  return new UndoWindow<string>({ send: (p) => sent.push(p), makeKey: () => `key-${++n}`, now: () => Date.now() });
}

beforeEach(() => { vi.useFakeTimers(); sent = []; n = 0; });
afterEach(() => { vi.useRealTimers(); });

describe("undo window", () => {
  it("sends nothing until the 5 s window closes, then sends once with the key made at choice time", () => {
    const w = make();
    const p = w.push("a");
    expect(p.key).toBe("key-1");
    vi.advanceTimersByTime(UNDO_MS - 1);
    expect(sent).toHaveLength(0);
    vi.advanceTimersByTime(1);
    expect(sent).toHaveLength(1);
    expect(sent[0].key).toBe("key-1");
    expect(sent[0].payload).toBe("a");
    expect(w.pending()).toHaveLength(0);
  });

  it("undo inside the window sends nothing, ever", () => {
    const w = make();
    w.push("a");
    vi.advanceTimersByTime(3000);
    expect(w.undo()?.payload).toBe("a");
    vi.advanceTimersByTime(60_000);
    expect(sent).toHaveLength(0);
  });

  it("undo after the window finds nothing (resolves are irreversible)", () => {
    const w = make();
    w.push("a");
    vi.advanceTimersByTime(UNDO_MS);
    expect(w.undo()).toBeNull();
    expect(sent).toHaveLength(1);
  });

  it("undoes the most recent decision first; older windows keep running", () => {
    const w = make();
    w.push("a");
    vi.advanceTimersByTime(1000);
    w.push("b");
    expect(w.undo()?.payload).toBe("b");
    vi.advanceTimersByTime(4000);
    expect(sent.map((s) => s.payload)).toEqual(["a"]);
  });

  it("each decision gets its own key and its own window", () => {
    const w = make();
    w.push("a");
    vi.advanceTimersByTime(2000);
    w.push("b");
    vi.advanceTimersByTime(3000);
    expect(sent.map((s) => s.key)).toEqual(["key-1"]);
    vi.advanceTimersByTime(2000);
    expect(sent.map((s) => s.key)).toEqual(["key-1", "key-2"]);
  });

  it("flush sends everything pending immediately", () => {
    const w = make();
    w.push("a");
    w.push("b");
    w.flush();
    expect(sent.map((s) => s.payload)).toEqual(["a", "b"]);
    vi.advanceTimersByTime(10_000);
    expect(sent).toHaveLength(2);
  });
});
