import { describe, expect, it } from "vitest";
import { SpeedCheck } from "./speedCheck";

describe("speed check", () => {
  it("fires on the 10th decision in a row under 1.5 s, once", () => {
    const s = new SpeedCheck();
    const fired: boolean[] = [];
    for (let i = 0; i < 12; i++) fired.push(s.record(900));
    expect(fired.indexOf(true)).toBe(9);
    expect(fired.filter(Boolean)).toHaveLength(1);
  });
  it("a slow decision resets the run", () => {
    const s = new SpeedCheck();
    for (let i = 0; i < 9; i++) expect(s.record(1000)).toBe(false);
    expect(s.record(1500)).toBe(false); // exactly 1.5 s is not "under"
    for (let i = 0; i < 9; i++) expect(s.record(1000)).toBe(false);
    expect(s.record(1000)).toBe(true);
  });
  it("reset (an undo) clears the run", () => {
    const s = new SpeedCheck();
    for (let i = 0; i < 9; i++) s.record(500);
    s.reset();
    expect(s.record(500)).toBe(false);
    expect(s.current).toBe(1);
  });
});
