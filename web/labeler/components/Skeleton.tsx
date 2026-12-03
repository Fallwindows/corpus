"use client";

import { useApp } from "./AppProvider";
import s from "./Skeleton.module.css";

/** Grey placeholder in the shape of the label screen while the next task loads (no "Loading…" text). */
export function TaskSkeleton() {
  const { t } = useApp();
  return (
    <div className={s.wrap} aria-busy="true" data-testid="loading">
      <span className="sr-only" role="status">{t("loading")}</span>
      <div className={s.head}><span className={`${s.bar} ${s.title}`} /><span className={`${s.bar} ${s.timer}`} /></div>
      <div className={`${s.shimmer} ${s.media}`} />
      <div className={s.chips}>{[0, 1, 2].map((i) => <span key={i} className={`${s.shimmer} ${s.chip}`} />)}</div>
      <div className={s.actions}><span className={`${s.shimmer} ${s.btn}`} /><span className={`${s.shimmer} ${s.btn}`} /></div>
    </div>
  );
}

/** A card-shaped placeholder (home status card). */
export function CardSkeleton({ lines = 3 }: { lines?: number }) {
  const { t } = useApp();
  return (
    <div className={`card ${s.card}`} aria-busy="true" data-testid="card-skeleton">
      <span className="sr-only" role="status">{t("loading")}</span>
      <span className={`${s.shimmer} ${s.cardTitle}`} />
      {Array.from({ length: lines }, (_, i) => <span key={i} className={`${s.shimmer} ${s.line}`} style={{ width: `${90 - i * 15}%` }} />)}
    </div>
  );
}
