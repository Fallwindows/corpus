// The UI against the contract's own examples (docs/contracts/decisions-examples.json, one card per type):
// our choice table, view helpers and suggestion logic must agree with what the server sends.
import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { DECISIONS, callsFor, type CardType } from "./decisions";
import { enterChoice, visibleSuggestion } from "./suggestion";
import type { DecisionCardData } from "./types";
import { boxesOf, disagreeingBoxes, focusRegion, imageSize, parseReason, sidesOf } from "./view";

const file = path.resolve(__dirname, "../../../../../docs/contracts/decisions-examples.json");
const ex = JSON.parse(readFileSync(file, "utf8")) as { cards: Record<CardType, DecisionCardData>; resolve_request: Record<string, unknown> };
const types = Object.keys(ex.cards) as CardType[];

describe("contract examples", () => {
  it("covers every card type our table knows", () => {
    expect(types.sort()).toEqual(Object.keys(DECISIONS).sort());
  });

  for (const type of ["disagreement", "review_reject", "major_fix", "recheck_fail", "gold_fail"] as CardType[]) {
    describe(type, () => {
      const card = ex.cards[type];
      it("offers exactly the choices (id, key, note) of decisions.ts, in the same order", () => {
        expect(card.choices.map((c) => [c.id, c.key, c.requires_note])).toEqual(DECISIONS[type].map((c) => [c.id, c.key, c.noteRequired]));
      });
      it("maps every choice to one resolve call per dispute behind the card", () => {
        for (const c of card.choices) {
          const calls = callsFor(type, c.id, card.dispute_refs);
          expect(calls, c.id).not.toBeNull();
          expect(calls!.length).toBe(card.dispute_refs.length);
        }
      });
      it("draws: two sides in comparison order, indexes inside each side's boxes, a finite focus region", () => {
        const s = sidesOf(card);
        expect(s.first).not.toBeNull();
        const d = card.comparison?.detail;
        if (d) {
          const a = boxesOf(s.first).length, b = boxesOf(s.second).length;
          const dis = disagreeingBoxes(card);
          for (const i of dis.first) expect(i).toBeLessThan(a);
          for (const i of dis.second) expect(i).toBeLessThan(b);
        }
        const r = focusRegion(card);
        const { w, h } = imageSize(card);
        expect(r.w).toBeGreaterThan(0);
        expect(r.x).toBeGreaterThanOrEqual(0);
        expect(r.x + r.w).toBeLessThanOrEqual(w + 1e-6);
        expect(r.y + r.h).toBeLessThanOrEqual(h + 1e-6);
      });
      it("shows the suggestion only when the card has one for a valid choice", () => {
        expect(visibleSuggestion(card)?.choice ?? null).toBe(card.suggestion?.choice ?? null);
        expect(enterChoice(card)).toBe(card.suggestion?.choice ?? null);
      });
    });
  }

  it("a gold fail compares gold (side A, solid) to the worker's answer", () => {
    const s = sidesOf(ex.cards.gold_fail);
    expect([s.first?.slot, s.second?.slot]).toEqual(["gold", "answer"]);
  });
  it("parses the reviewer's reasons in the examples", () => {
    for (const c of Object.values(ex.cards)) if (c.review?.reason) expect(parseReason(c.review.reason).chips.length + (parseReason(c.review.reason).note ? 1 : 0)).toBeGreaterThan(0);
  });
});
