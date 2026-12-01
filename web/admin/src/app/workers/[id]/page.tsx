"use client";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useMemo } from "react";
import { ErrorBox, KindBadge, Loading, NotAvailable, PageHead, StatusBadge } from "@/components/bits";
import { api } from "@/lib/api";
import { useDisputes } from "@/lib/hooks";
import { useI18n, type Key } from "@/lib/i18n";
import { useLoad } from "@/lib/useLoad";
import { formatAge, shortId } from "@/lib/util";

const LADDER: Record<string, Key> = {
  trial: "wd.ladderTrial",
  trial_failed: "wd.ladderTrialFailed",
  standard: "wd.ladderStandard",
  probation: "wd.ladderProbation",
  flagged: "wd.ladderFlagged",
  reviewer: "wd.ladderReviewer",
  cut_off: "wd.ladderCutOff",
};

export default function WorkerDetail() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const fn = useCallback((s: AbortSignal) => api.worker(id, s), [id]);
  const { data: w, error, loading, reload } = useLoad(fn);
  const disputes = useDisputes();
  const mine = useMemo(() => (disputes.data ?? []).filter((d) => d.labeler_id === id), [disputes.data, id]);
  const total = w ? w.checks_passed + w.checks_failed : 0;

  return (
    <>
      <p className="back">
        <Link href="/workers">← {t("nav.workers")}</Link>
      </p>
      <PageHead title={t("wd.title")}>
        <span className="mono">{id}</span>
      </PageHead>
      {error && (error.status === 404 ? <div className="callout warn" role="alert">{t("workers.notFound")}</div> : <ErrorBox error={error} onRetry={reload} />)}
      {loading && !w && <Loading />}
      {w && (
        <>
          <div className={`callout ladder st-${w.status}`}>
            <StatusBadge status={w.status} /> {w.flagged && <span className="flag">⚑ {t("col.flagged")}</span>}
            <div>{t(LADDER[w.status])}</div>
          </div>
          <dl className="facts">
            <div><dt>{t("col.trial")}</dt><dd>{w.trial_passes}</dd></div>
            <div><dt>{t("col.passed")}</dt><dd>{w.checks_passed}</dd></div>
            <div><dt>{t("col.failed")}</dt><dd>{w.checks_failed}{total > 0 && <span className="muted small"> ({((100 * w.checks_failed) / total).toFixed(1)}%)</span>}</dd></div>
            <div><dt>{t("col.version")}</dt><dd>{w.status_version}</dd></div>
          </dl>
          <section className="card" aria-labelledby="h-hist">
            <h2 id="h-hist">{t("wd.history")}</h2>
            <NotAvailable>{t("wd.historyNA")}</NotAvailable>
          </section>
          <section className="card" aria-labelledby="h-disp">
            <h2 id="h-disp">{t("wd.disputes")} ({mine.length})</h2>
            {mine.length === 0 ? (
              <p className="muted">{t("common.none")}</p>
            ) : (
              <ul className="plain">
                {mine.map((d) => (
                  <li key={d.dispute_ref}>
                    <Link href={`/disputes/${encodeURIComponent(d.dispute_ref)}`} className="mono">{shortId(d.dispute_ref)}</Link>{" "}
                    <KindBadge kind={d.kind} /> <span className="muted small">{formatAge(d.created_at)}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
    </>
  );
}
