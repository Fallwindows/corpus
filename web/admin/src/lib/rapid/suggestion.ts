// What the suggestion strip shows and what Enter does. Pure: unit-tested.
// The server decides when a suggestion is hidden: audited cards arrive with `suggestion: null`
// (decisions.md #61), so "hidden" and "absent" look the same here, by design.
import { findChoice } from "./decisions";
import type { DecisionCardData, Suggestion } from "./types";

/** The suggestion to display, or null: none given (or audited), or not a valid choice for this card type. */
export function visibleSuggestion(card: DecisionCardData): Suggestion | null {
  if (card.audit || !card.suggestion) return null;
  return findChoice(card.card_type, card.suggestion.choice) ? card.suggestion : null;
}

/** Enter accepts the highlighted suggestion; with nothing highlighted it does nothing (never auto-applied). */
export function enterChoice(card: DecisionCardData): string | null {
  return visibleSuggestion(card)?.choice ?? null;
}

/** The two fields the resolve body carries about the suggestion. */
export function suggestionFields(card: DecisionCardData, picked: string): { shown: Suggestion["choice"] | null; accepted: boolean | null } {
  const s = visibleSuggestion(card);
  return s ? { shown: s.choice, accepted: s.choice === picked } : { shown: null, accepted: null };
}
