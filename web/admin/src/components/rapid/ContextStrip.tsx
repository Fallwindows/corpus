"use client";
// Collapsed context: project, class list with colours, the instruction paragraph about the disputed classes,
// comparer score and the labeler card. Admin-only (labeler identity is never shown to reviewers).
import { useI18n } from "@/lib/i18n";
import type { DecisionCardData } from "@/lib/rapid/types";
import { formatAge } from "@/lib/util";
import { StatusBadge } from "@/components/bits";
import { classLabel, disputedParagraph, ordinal, plainMd } from "./names";
import { parseReason } from "@/lib/rapid/view";

/** The chip's translated name, or its id made readable when the admin strings have no entry for it. */
function reasonLabel(id: string, t: (k: never) => string | undefined): string {
  return t(`reason.${id}` as never) ?? (id.charAt(0).toUpperCase() + id.slice(1).replace(/_/g, " "));
}

export function ReviewerSays({ card }: { card: DecisionCardData }) {
  const { t } = useI18n();
  const r = card.review;
  if (!r || !r.reason) return null;
  const p = parseReason(r.reason);
  return (
    <div className="rr-reviewer" data-testid="reviewer-says">
      <b>{t("rr.reviewerSays")}</b>
      {p.chips.map((c) => (
        <span key={c} className="rr-pill">{reasonLabel(c, t as (k: never) => string | undefined)}</span>
      ))}
      {p.note && <span className="rr-note">“{p.note}”</span>}
    </div>
  );
}

export function ContextStrip({ card, open, onToggle }: { card: DecisionCardData; open: boolean; onToggle: () => void }) {
  const { t, lang } = useI18n();
  const w = card.labels.find((l) => l.worker)?.worker ?? null;
  const reviewer = card.review?.reviewer ?? null;
  const para = plainMd(disputedParagraph(card, lang));
  return (
    <section className={`rr-ctx ${open ? "open" : ""}`} aria-label={t("rr.ctx.show")} data-testid="context-strip">
      <button type="button" className="rr-ctx-toggle" onClick={onToggle} aria-expanded={open} tabIndex={-1}>
        <span className="rr-type">{t(`rr.type.${card.card_type}` as never)}</span>
        <span className="rr-proj">{card.project.name}</span>
        <span className="rr-swatches" aria-hidden>
          {card.project.classes.map((c) => <i key={c.id} style={{ background: c.color }} />)}
        </span>
        {card.score !== null && <span className="rr-score">{card.score.toFixed(2)}</span>}
        {w && <span className="rr-who">{w.display_name} <em>{t(`status.${w.status}`)}</em></span>}
        <span className="rr-age">{t("rr.age", { age: formatAge(card.created_at) })}</span>
        <span className="rr-more">{open ? t("rr.ctx.hide") : t("rr.ctx.show")} <kbd>I</kbd></span>
      </button>
      {open && (
        <div className="rr-ctx-body">
          <div>
            <h3>{t("rr.ctx.project")}</h3>
            <p>{card.project.name} <span className="muted">· {card.project.comparer}</span></p>
            <h3>{t("rr.ctx.classes")}</h3>
            <ul className="rr-classlist">
              {card.project.classes.map((c) => (
                <li key={c.id}><i style={{ background: c.color }} aria-hidden /> {classLabel(card.project.classes, c.id, lang)}</li>
              ))}
            </ul>
          </div>
          <div>
            <h3>{t("rr.ctx.instruction")}</h3>
            <p className="rr-instr">{para || "—"}</p>
            {card.comparison && (
              <>
                <h3>{t("rr.ctx.score")}</h3>
                <p data-testid="score">
                  {t("rr.ctx.scoreOf", { s: card.comparison.detail.score.toFixed(2), t: (card.comparison.detail.threshold ?? 0).toFixed(2) })}
                  {card.comparison.detail.threshold_name ? <span className="muted"> ({card.comparison.detail.threshold_name})</span> : null}
                </p>
              </>
            )}
          </div>
          <div>
            <h3>{t("rr.ctx.labeler")} <small className="muted">{t("rr.ctx.adminOnly")}</small></h3>
            {card.labels.filter((l) => l.worker).map((l) => {
              const x = l.worker!;
              return (
                <p key={l.slot} className="rr-labeler" data-testid="labeler-card">
                  <b>{x.display_name}</b> <StatusBadge status={x.status} />
                  <br />
                  <span>{x.agreement_rate !== null ? t("rr.ctx.agreement", { p: Math.round(x.agreement_rate * 100) }) : "—"}</span>
                  {" · "}<span>{t("rr.ctx.openDisputes", { n: x.open_disputes })}</span>
                  {x.fails_this_week > 0 && <>{" · "}<strong className="flag">{t("rr.ctx.failsWeek", { ord: ordinal(x.fails_this_week, lang) })}</strong></>}
                </p>
              );
            })}
            {reviewer && reviewer.upheld_rate !== null && (
              <p className="muted small">{reviewer.display_name}: {t("rr.ctx.reviewer", { p: Math.round(reviewer.upheld_rate * 100), n: reviewer.calls })}</p>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
