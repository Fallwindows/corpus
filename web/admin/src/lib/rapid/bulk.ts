// Bulk resolve dialog logic, pure and unit-tested (bulk.test.ts). The count and the first pictures come from a dry run
// (POST /decisions/bulk with dry_run: true, decisions.md #84), so a class pair is counted exactly.
import { ApiError } from "../api";
import { choicesFor, type CardType, type ChoiceId } from "./decisions";
import type { BulkBody, BulkResult, DecisionCardData } from "./types";

export const BULK_MAX = 200;
export const CLASS_PAIR_RE = /^[a-z0-9_-]+:[a-z0-9_-]+$/;
const UUID36 = /^[0-9a-f-]{36}$/i;

/** Choices a bulk run may use: a pair disagreement takes only both_fine / both_wrong in bulk (contract). */
export function bulkChoices(kind: CardType) {
  return choicesFor(kind).filter((c) => kind !== "disagreement" || c.id === "both_fine" || c.id === "both_wrong");
}

export interface BulkForm { kind: CardType; labeler: string; classPair: string; choice: ChoiceId }

export const validLabeler = (v: string) => v.trim() === "" || UUID36.test(v.trim());
export const validClassPair = (v: string) => v.trim() === "" || CLASS_PAIR_RE.test(v.trim().toLowerCase());

function filterOf(f: BulkForm): BulkBody["filter"] {
  const classPair = f.classPair.trim().toLowerCase();
  return { kind: f.kind, ...(f.labeler.trim() ? { labeler_id: f.labeler.trim() } : {}), ...(classPair ? { class_pair: classPair } : {}) };
}

/** The dry run asks with the choice already chosen and no note or count. */
export function dryRunBody(f: BulkForm): BulkBody {
  return { filter: filterOf(f), choice: f.choice, dry_run: true };
}

export function runBody(f: BulkForm, note: string, expectedCount: number): BulkBody {
  return { filter: filterOf(f), choice: f.choice, note: note.trim(), expected_count: expectedCount };
}

export interface Counted { count: number; capped: boolean; thumbs: DecisionCardData[] }

/** What the dialog shows from a dry run: the exact count, whether it is over the cap, and up to 6 pictures (never an audit card). */
export function counted(res: BulkResult): Counted {
  const capped = res.capped === true || res.count > BULK_MAX;
  return { count: res.count, capped, thumbs: (res.preview ?? []).filter((c) => !c.audit).slice(0, 6) };
}

export interface ConfirmState { counted: Counted | null; stale: boolean; note: string; typed: string; busy: boolean }

/** Confirm needs a fresh exact count within the cap, a note, and the count typed back. */
export function canConfirm(s: ConfirmState): boolean {
  const c = s.counted;
  return !!c && !s.stale && c.count > 0 && !c.capped && s.note.trim().length > 0 && s.typed.trim() === String(c.count) && !s.busy;
}

/** 409 INVALID_STATE "bulk count is N, expected M": the group changed since the dry run. */
export function countMismatch(e: unknown): { now: number | null } | null {
  if (!(e instanceof ApiError) || e.status !== 409 || e.code !== "INVALID_STATE") return null;
  const m = /bulk count is (\d+)/.exec(e.message);
  return { now: m ? parseInt(m[1], 10) : null };
}
