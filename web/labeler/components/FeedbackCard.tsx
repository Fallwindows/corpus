"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { getFeedback } from "@/lib/api";
import { useApp } from "./AppProvider";
import s from "./FeedbackCard.module.css";

/**
 * On app open, when there is new feedback: ONE card first ("2 of your labels were corrected. See why.").
 * Corrections come straight from /me (`corrections_unseen`); other news (a label not accepted, a practice
 * task that did not match) is counted from the unseen feedback rows. It opens the before/after view, which
 * marks the feedback seen, so the card clears.
 */
export function FeedbackCard() {
  const { t, workerId, me } = useApp();
  const unseen = me?.feedback_unseen ?? 0;
  const corrections = me?.corrections_unseen ?? 0;
  const [other, setOther] = useState<{ rejected: number; gold: number }>({ rejected: 0, gold: 0 });

  useEffect(() => {
    if (!workerId || unseen <= 0 || corrections > 0) { setOther({ rejected: 0, gold: 0 }); return; }
    let live = true;
    getFeedback(workerId).then((f) => {
      if (!live) return;
      const n = (o: string) => f.items.filter((i) => !i.seen && i.outcome === o).length;
      setOther({ rejected: n("rejected"), gold: n("failed") });
    }).catch(() => {});
    return () => { live = false; };
  }, [workerId, unseen, corrections]);

  const line = corrections > 0 ? (corrections === 1 ? t("fbCorrected1") : t("fbCorrectedN", { n: corrections }))
    : other.rejected ? (other.rejected === 1 ? t("fbRejected1") : t("fbRejectedN", { n: other.rejected }))
    : other.gold ? (other.gold === 1 ? t("fbGold1") : t("fbGoldN", { n: other.gold })) : null;
  if (!line || unseen <= 0) return null;
  const bad = corrections === 0;
  return (
    <section className={`${s.card} ${bad ? s.bad : ""}`} data-testid="feedback-card" aria-label={line}>
      <div className={s.row}>
        <span className={s.ic} aria-hidden="true">
          {bad
            ? <svg width="20" height="20" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round"><path d="M4 4l8 8M12 4l-8 8" /></svg>
            : <svg width="20" height="20" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M3 13l.7-3L10.5 3.2a1.4 1.4 0 0 1 2 0l.3.3a1.4 1.4 0 0 1 0 2L6 12.3z" /></svg>}
        </span>
        <p className={s.text}>{line}</p>
      </div>
      <Link href="/work?feedback=1" className="btn" data-testid="feedback-see">{t("fbSee")}</Link>
    </section>
  );
}
