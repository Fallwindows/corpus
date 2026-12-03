import type { Key } from "@/lib/i18n";
import type { DecisionCardData, ProjectClass, Slot } from "@/lib/rapid/types";
import type { ChoiceId } from "@/lib/rapid/decisions";

/** Class display name in the current language; falls back to the id. */
export function classLabel(classes: ProjectClass[], id: string, lang: "en" | "es"): string {
  const c = classes.find((x) => x.id === id);
  return c ? (lang === "es" ? c.label_es : c.label_en) : id;
}
export const classColor = (classes: ProjectClass[], id: string): string => classes.find((x) => x.id === id)?.color ?? "#777";

/** Name of a label slot on this card type. */
export function slotKey(card: DecisionCardData, slot: Slot): Key {
  switch (slot) {
    case "A": return "rr.role.a";
    case "B": return "rr.role.b";
    case "correction": return "rr.role.correction";
    case "gold": return "rr.role.gold";
    case "answer": return "rr.role.answer";
    case "original": return card.card_type === "major_fix" ? "rr.role.original" : "rr.role.label";
  }
}

/** i18n key for a choice's button text; "Uphold" is shorter on a recheck card (no "reviewer" framing). */
export function choiceKey(card: DecisionCardData, id: ChoiceId): Key {
  if (id === "uphold" && card.card_type === "recheck_fail") return "choice.uphold_short";
  return `choice.${id}` as Key;
}
export const choiceHelpKey = (id: ChoiceId): Key => `choice.${id}.help` as Key;

export function ordinal(n: number, lang: "en" | "es"): string {
  if (lang === "es") return `${n}.º`;
  const v = n % 100;
  if (v >= 11 && v <= 13) return `${n}th`;
  return `${n}${["th", "st", "nd", "rd"][n % 10 > 3 ? 0 : n % 10]}`;
}

/** The instruction paragraph that talks about the disputed classes, else the first paragraph. */
export function disputedParagraph(card: DecisionCardData, lang: "en" | "es"): string {
  const paras = card.project.instructions_md.split(/\n\s*\n/).map((p) => p.trim()).filter(Boolean);
  if (!paras.length) return "";
  const ids = new Set<string>();
  card.comparison?.detail.class_mismatches.forEach((m) => { ids.add(m.a_cls); ids.add(m.b_cls); });
  card.class_pairs.forEach((p) => p.split(":").forEach((x) => ids.add(x)));
  if (!ids.size) {
    const d = card.comparison?.detail;
    const first = card.labels.find((l) => l.slot === card.comparison?.between[0]);
    d?.unmatched_a.forEach((i) => first?.payload.boxes?.[i] && ids.add(first.payload.boxes[i].cls));
    const second = card.labels.find((l) => l.slot === card.comparison?.between[1]);
    d?.unmatched_b.forEach((i) => second?.payload.boxes?.[i] && ids.add(second.payload.boxes[i].cls));
  }
  const names = [...ids].flatMap((id) => {
    const c = card.project.classes.find((x) => x.id === id);
    return [id, c?.label_en, c?.label_es].filter(Boolean).map((s) => String(s).toLowerCase());
  });
  const hit = paras.find((p) => names.some((n) => p.toLowerCase().includes(n)));
  void lang;
  return hit ?? paras[0];
}

/** Strips the bold markers of the tiny markdown subset the instructions use. */
export const plainMd = (s: string): string => s.replace(/\*\*(.+?)\*\*/g, "$1").replace(/[_`]/g, "");
