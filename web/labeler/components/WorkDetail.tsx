"use client";

import { statusOf, type FeedbackDetail, type FeedbackItem } from "@/lib/api";
import { CHIP_KEY } from "@/lib/reasons";
import { ago } from "@/lib/time";
import type { MsgKey } from "@/lib/i18n";
import { useApp } from "./AppProvider";
import { LabelDiff } from "./LabelDiff";
import { StatusBadge } from "./StatusBadge";
import s from "./WorkDetail.module.css";

/** A practice (gold) task: right or not, and that is all. The answer is never in the data, so it cannot be shown or shared. */
export function GoldResult({ item }: { item: FeedbackItem }) {
  const { t, lang } = useApp();
  return (
    <div className={s.wrap} data-testid="work-detail" data-status={statusOf(item)}>
      <div className={s.head}>
        <StatusBadge status={statusOf(item)} />
        <span className={s.meta}>{ago(item.updated_at, lang)}</span>
      </div>
      <div className={`card ${s.gold}`} data-testid="gold-result">
        <p className={s.big}>{item.outcome === "passed" ? t("stGoldPass") : t("stGoldFail")}</p>
        <p className="muted">{t("workGoldNote")}</p>
      </div>
    </div>
  );
}

/**
 * One of the worker's labels: what happened, the reviewer's reason (chips and note, never who), an admin's
 * note, and for a corrected label the before/after view.
 */
export function WorkDetail({ detail }: { detail: FeedbackDetail }) {
  const { t, lang, workerId } = useApp();
  if (!workerId) return null;
  const f = detail.feedback;
  const status = statusOf(f);
  const chips = detail.reason?.chips ?? [];
  const note = detail.reason?.note ?? null;
  const showReason = status === "corrected" || status === "rejected";
  return (
    <div className={s.wrap} data-testid="work-detail" data-status={status}>
      <div className={s.head}>
        <StatusBadge status={status} />
        <span className={s.meta}>
          {f.severity && status === "corrected" ? `${f.severity === "minor" ? t("sevMinor") : t("sevMajor")} · ` : ""}
          {detail.project.name} · {ago(f.updated_at, lang)}
        </span>
      </div>
      <LabelDiff key={f.task_ref} workerId={workerId}
        src={{ asset: detail.asset, project: detail.project, schema_id: detail.schema_id, schema_version: detail.schema_version,
               payload: detail.original.payload, corrected_payload: detail.corrected?.payload ?? null }} />
      {showReason && (
        <section className="stack" style={{ gap: 8 }} aria-label={t("reviewerReason")}>
          <h3 style={{ margin: 0, fontSize: "1rem" }}>{t("reviewerReason")}</h3>
          {chips.length > 0 || note ? (
            <>
              {chips.length > 0 && (
                <ul className={s.reasons} data-testid="reason-chips">
                  {chips.map((r) => <li key={r} className={s.rchip}>{CHIP_KEY[r] ? t(CHIP_KEY[r] as MsgKey) : r}</li>)}
                </ul>
              )}
              {note && <p className={s.note} data-testid="reason-note">{note}</p>}
            </>
          ) : <p className="muted">{t("noReason")}</p>}
        </section>
      )}
      {detail.admin_note && (
        <section className="stack" style={{ gap: 8 }} aria-label={t("adminNoteForYou")}>
          <h3 style={{ margin: 0, fontSize: "1rem" }}>{t("adminNoteForYou")}</h3>
          <p className={s.note} data-testid="admin-note">{detail.admin_note}</p>
        </section>
      )}
    </div>
  );
}
