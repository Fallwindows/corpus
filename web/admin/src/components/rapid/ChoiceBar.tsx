"use client";
// The fixed bottom bar: at most four choices, each with its key printed on it, plus optional reason chips (Shift+1..9).
import { useI18n } from "@/lib/i18n";
import { REASON_CHIPS, type ChoiceId } from "@/lib/rapid/decisions";
import { visibleSuggestion } from "@/lib/rapid/suggestion";
import type { DecisionCardData } from "@/lib/rapid/types";
import { choiceHelpKey, choiceKey } from "./names";

interface Props {
  card: DecisionCardData;
  reasons: string[];
  onReason: (id: string) => void;
  onPick: (id: ChoiceId) => void;
  /** a choice waiting for its required note */
  noteFor: ChoiceId | null;
}

export function ChoiceBar({ card, reasons, onReason, onPick, noteFor }: Props) {
  const { t } = useI18n();
  const sug = visibleSuggestion(card);
  const tone = (id: ChoiceId) => (["both_wrong", "uphold", "fail_stands"].includes(id) ? "danger" : ["both_fine", "overturn", "use_correction", "pass_them"].includes(id) ? "ok" : "neutral");
  return (
    <div className="rr-bar" data-testid="choice-bar">
      {sug && (
        <p className="rr-sug" data-testid="suggestion" role="note">
          <b>{t("rr.suggested")}: {t(choiceKey(card, sug.choice))}.</b> {sug.reason}. <kbd>Enter</kbd> {t("rr.suggestedEnter")}
        </p>
      )}
      <div className="rr-reasons" role="group" aria-label={t("rr.reasons")}>
        {REASON_CHIPS.map((id, i) => (
          <button key={id} type="button" className="rr-reason" aria-pressed={reasons.includes(id)} onClick={() => onReason(id)} tabIndex={-1}>
            <kbd>⇧{i + 1}</kbd> {t(`reason.${id}`)}
          </button>
        ))}
      </div>
      <div className="rr-choices" role="group" aria-label={t("rr.title")}>
        {card.choices.map((c) => {
          const suggested = sug?.choice === c.id;
          return (
            <button
              key={c.id}
              type="button"
              className={`rr-choice ${tone(c.id)} ${suggested ? "suggested" : ""} ${noteFor === c.id ? "armed" : ""}`}
              data-choice={c.id}
              data-testid={`choice-${c.id}`}
              title={t(choiceHelpKey(c.id))}
              aria-keyshortcuts={c.key}
              onClick={() => onPick(c.id)}
            >
              <kbd>{c.key}</kbd>
              <span className="rr-choice-l">{t(choiceKey(card, c.id))}</span>
              {suggested && <span className="rr-star">{t("rr.suggestedBadge")}</span>}
            </button>
          );
        })}
      </div>
    </div>
  );
}
