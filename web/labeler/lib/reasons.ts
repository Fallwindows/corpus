/**
 * Reviewer reason chips. Ids follow docs/contracts/behavior.md §6a. The review request has one free
 * `reason` string: one chip and an optional short note, packed as "chip: note" (the server splits it the same way).
 */
import type { MsgKey } from "./i18n";

export const REJECT_CHIPS = ["wrong_class", "box_too_loose", "missed_object", "extra_object", "blurry_image", "other"] as const;
export type RejectChip = (typeof REJECT_CHIPS)[number];

export const CHIP_KEY: Record<string, MsgKey> = {
  wrong_class: "chipWrongClass",
  box_too_loose: "chipLoose",
  box_too_tight: "chipTight",
  missed_object: "chipMissed",
  extra_object: "chipExtra",
  blurry_image: "chipImage",
  unclear_instructions: "chipUnclear",
  other: "chipOther",
};

export const NOTE_MAX = 140;

/** `<chip id>[: note]`: the one format the server reads (behavior.md §6a, `parse_reason`). */
export function packReason(chip: string, note: string): string {
  const n = note.trim().replace(/\s+/g, " ").slice(0, NOTE_MAX);
  return n ? `${chip}: ${n}` : chip;
}

export function unpackReason(reason: string | null | undefined): { chips: string[]; note: string } {
  if (!reason?.trim()) return { chips: [], note: "" };
  const m = /^([a-z][a-z0-9_]{1,39})(?:: (.*))?$/s.exec(reason.trim());
  // anything that is not "<chip>[: note]" (older reviews) is a note
  return m ? { chips: [m[1]], note: (m[2] ?? "").trim() } : { chips: [], note: reason.trim() };
}
