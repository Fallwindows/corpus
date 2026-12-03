// The one place that says what each Rapid Resolve choice does (docs/plans/ui-stage.md, "One card per
// decision"). A card sits on top of one or more disputes; every choice maps to a resolve call per dispute
// (approve / reject / accept_correction, plus gold_wrong on a gold fail). The server applies all of them in one
// transaction when we POST the card's choice; this table is also what the detail page and the fake API use,
// so the three can never drift apart.

export type CardType = "disagreement" | "review_reject" | "major_fix" | "recheck_fail" | "gold_fail";

export type ChoiceId =
  | "a_right" | "b_right" | "both_fine" | "both_wrong"
  | "uphold" | "overturn"
  | "use_correction" | "keep_original"
  | "fail_stands" | "pass_them" | "gold_wrong";

export type Resolution = "approve" | "reject" | "accept_correction";

/** One resolve call on one dispute behind the card. `side` says which dispute of the pair (disagreement only). */
export interface ResolveCall {
  side: "a" | "b" | "only";
  resolution: Resolution;
  /** gold_failed only: also undoes the trial failure and flags the gold asset */
  gold_wrong?: boolean;
}

export interface ChoiceDef {
  id: ChoiceId;
  /** the key printed on the button */
  key: string;
  /** i18n key suffix: `choice.<id>` / `choice.<id>.help` */
  tone: "ok" | "danger" | "neutral";
  /** a note is required before this choice can be sent */
  noteRequired: boolean;
  calls: ResolveCall[];
}

const c = (
  id: ChoiceId, key: string, tone: ChoiceDef["tone"], noteRequired: boolean, calls: ResolveCall[],
): ChoiceDef => ({ id, key, tone, noteRequired, calls });

/** Order matters: the first choice is "swipe right", the last is "swipe left". */
export const DECISIONS: Record<CardType, ChoiceDef[]> = {
  disagreement: [
    c("a_right", "1", "neutral", false, [{ side: "a", resolution: "approve" }, { side: "b", resolution: "reject" }]),
    c("b_right", "2", "neutral", false, [{ side: "a", resolution: "reject" }, { side: "b", resolution: "approve" }]),
    c("both_fine", "3", "ok", false, [{ side: "a", resolution: "approve" }, { side: "b", resolution: "approve" }]),
    c("both_wrong", "4", "danger", true, [{ side: "a", resolution: "reject" }, { side: "b", resolution: "reject" }]),
  ],
  review_reject: [
    c("uphold", "R", "danger", false, [{ side: "only", resolution: "reject" }]),
    c("overturn", "A", "ok", false, [{ side: "only", resolution: "approve" }]),
  ],
  major_fix: [
    c("use_correction", "C", "ok", false, [{ side: "only", resolution: "accept_correction" }]),
    c("keep_original", "A", "neutral", false, [{ side: "only", resolution: "approve" }]),
    c("both_wrong", "R", "danger", true, [{ side: "only", resolution: "reject" }]),
  ],
  recheck_fail: [
    c("uphold", "R", "danger", false, [{ side: "only", resolution: "reject" }]),
    c("overturn", "A", "ok", false, [{ side: "only", resolution: "approve" }]),
  ],
  gold_fail: [
    c("fail_stands", "R", "danger", false, [{ side: "only", resolution: "reject" }]),
    c("pass_them", "A", "ok", false, [{ side: "only", resolution: "approve" }]),
    c("gold_wrong", "G", "neutral", true, [{ side: "only", resolution: "approve", gold_wrong: true }]),
  ],
};

export function choicesFor(type: CardType): ChoiceDef[] {
  return DECISIONS[type];
}

export function findChoice(type: CardType, id: string): ChoiceDef | undefined {
  return DECISIONS[type].find((x) => x.id === id);
}

export function choiceByKey(type: CardType, key: string): ChoiceDef | undefined {
  const k = key.toUpperCase();
  return DECISIONS[type].find((x) => x.key === k);
}

/** The per-dispute resolve calls for a choice. `disputes` are the card's dispute refs: A's then B's on a pair. */
export function callsFor(
  type: CardType, id: string, disputes: string[],
): { dispute_ref: string; resolution: Resolution; gold_wrong?: boolean }[] | null {
  const def = findChoice(type, id);
  if (!def) return null;
  const out = def.calls.map((call) => {
    const ref = call.side === "b" ? disputes[1] : disputes[0];
    return { dispute_ref: ref, resolution: call.resolution, ...(call.gold_wrong ? { gold_wrong: true } : {}) };
  });
  return out.some((x) => !x.dispute_ref) ? null : out;
}

/** Reason chips on Shift+1..9 (optional). The ids are sent as `reasons[]`. */
export const REASON_CHIPS = [
  "near_miss", "box_too_loose", "wrong_class", "missed_animal", "extra_box", "unclear_instructions", "bad_image",
] as const;
export type ReasonChip = (typeof REASON_CHIPS)[number];
