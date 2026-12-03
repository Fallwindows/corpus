"use client";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useCallback, useEffect, useMemo, useState } from "react";
import { ErrorBox, KindBadge, PageHead, Skeleton, StatusBadge } from "@/components/bits";
import { WorkerActionDialog } from "@/components/workers/WorkerActionDialog";
import { api, ApiError } from "@/lib/api";
import { useDisputes } from "@/lib/hooks";
import { useI18n, type Key } from "@/lib/i18n";
import { useLoad } from "@/lib/useLoad";
import { formatAge, shortId } from "@/lib/util";
import {
  pctText, reviewerFlagged, sagaProgress, timelineKind, visibleActions, type HistoryEntry, type SagaSummary, type WorkerAction, type WorkerActionResult,
} from "@/lib/workers";

const LADDER: Record<string, Key> = {
  trial: "wd.ladderTrial", trial_failed: "wd.ladderTrialFailed", standard: "wd.ladderStandard", probation: "wd.ladderProbation",
  flagged: "wd.ladderFlagged", reviewer: "wd.ladderReviewer", cut_off: "wd.ladderCutOff",
};
const KNOWN_EVENTS = new Set(["check_pass", "check_fail", "recheck_pass", "recheck_fail", "gold_pass", "gold_fail", "gold_overturned", "status_change", "admin_override", "reviewer_upheld", "reviewer_overturned", "saga_started", "saga_done"]);
const CHECK_KINDS = ["check_pass", "check_fail", "recheck_pass", "recheck_fail", "gold_pass", "gold_fail", "gold_overturned", "reviewer_upheld", "reviewer_overturned"];

function Saga({ s }: { s: SagaSummary }) {
  const { t } = useI18n();
  const p = sagaProgress(s);
  return (
    <div className="saga" data-testid="saga">
      <div className="tl-head"><b>{t(s.kind === "probation_recheck" ? "wd.sagaProbation" : "wd.sagaCutoff")}</b> <span className="badge">{t(`wd.sagaState.${s.state}` as never)}</span> <span className="muted small">{formatAge(s.created_at)}</span></div>
      <div className="meter" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={p.pct} aria-label={t("wd.recheck")}><span style={{ width: `${p.pct}%` }} /></div>
      <p className="muted small">{t("wd.sagaCounts", { passed: s.passed, failed: s.failed, queued: s.queued })} ({p.pct}%)</p>
    </div>
  );
}

export default function WorkerDetail() {
  const { t } = useI18n();
  const { id } = useParams<{ id: string }>();
  const fn = useCallback((s: AbortSignal) => api.workerDetail(id, s), [id]);
  const { data: w, error, loading, reload } = useLoad(fn);
  const disputes = useDisputes();
  const mine = useMemo(() => (disputes.data ?? []).filter((d) => d.labeler_id === id), [disputes.data, id]);
  const [action, setAction] = useState<WorkerAction | null>(null);
  const [done, setDone] = useState<WorkerActionResult | null>(null);

  // timeline: keyset pages, newest first
  const [hist, setHist] = useState<HistoryEntry[]>([]);
  const [hNext, setHNext] = useState<string | null>(null);
  const [hLoading, setHLoading] = useState(true);
  const [hErr, setHErr] = useState<ApiError | null>(null);
  const [hTick, setHTick] = useState(0);
  useEffect(() => {
    const c = new AbortController();
    setHLoading(true); setHErr(null);
    api.workerHistory(id, null, c.signal).then(
      (p) => { if (c.signal.aborted) return; setHist(p.items); setHNext(p.next_cursor); setHLoading(false); },
      (e) => { if (c.signal.aborted) return; setHErr(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e))); setHLoading(false); },
    );
    return () => c.abort();
  }, [id, hTick]);
  async function older() {
    if (!hNext) return;
    try {
      const p = await api.workerHistory(id, hNext);
      setHist((h) => [...h, ...p.items]);
      setHNext(p.next_cursor);
    } catch (e) { setHErr(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e))); }
  }

  const refreshAll = () => { reload(); setHTick((n) => n + 1); };
  const timeline = hist.filter((e) => ["admin", "status", "saga"].includes(timelineKind(e)));
  const checks = hist.filter((e) => CHECK_KINDS.includes(e.kind));
  const total = w ? w.checks_passed + w.checks_failed : 0;
  const statusLabel = (s: string | null | undefined) => (s ? t(`status.${s}` as never) : "—");

  const evLabel = (e: HistoryEntry) => {
    return KNOWN_EVENTS.has(e.kind) ? t(`wd.ev.${e.kind}` as never) : t("wd.ev.other");
  };

  return (
    <>
      <p className="back"><Link href="/workers">← {t("nav.workers")}</Link></p>
      <PageHead title={w ? w.display_name : t("wd.title")}>
        <span className="mono">{id}</span>
        <button type="button" className="btn" onClick={refreshAll}>{t("common.refresh")}</button>
      </PageHead>
      {error && (error.status === 404 ? <div className="callout warn" role="alert">{t("workers.notFound")}</div> : <ErrorBox error={error} onRetry={reload} />)}
      {loading && !w && <Skeleton lines={6} />}
      {w && (
        <>
          <div className={`callout ladder st-${w.status}`}>
            <StatusBadge status={w.status} /> {w.flagged && <span className="flag">⚑ {t("col.flagged")}</span>}
            <span className="muted small">v{w.status_version}</span>
            <div>{t(LADDER[w.status])}</div>
          </div>

          {done && <div className="callout ok" role="status" data-testid="action-done">{t("wa.done", { msg: done.message })}</div>}

          <section className="card" aria-labelledby="h-act">
            <h2 id="h-act">{t("wd.actions")}</h2>
            {visibleActions(w.allowed_actions).length === 0 ? <p className="muted">{t("wd.noActions")}</p> : (
              <div className="action-bar">
                {visibleActions(w.allowed_actions).map((a) => (
                  <button key={a} type="button" className={`btn ${a === "cut_off" ? "danger" : ""}`} onClick={() => { setDone(null); setAction(a); }} data-testid={`act-${a}`}>
                    {t(`wd.action.${a}` as never)}
                  </button>
                ))}
              </div>
            )}
          </section>

          <dl className="facts">
            <div><dt>{t("wd.country")}</dt><dd>{w.country}</dd></div>
            <div><dt>{t("wd.created")}</dt><dd>{new Date(w.created_at).toLocaleDateString()}</dd></div>
            <div><dt>{t("wd.timezone")}</dt><dd>{w.timezone ?? "—"}</dd></div>
            <div><dt>{t("col.trial")}</dt><dd>{w.trial_passes}{w.trial_size ? ` / ${w.trial_size}` : ""}</dd></div>
            <div><dt>{t("col.passed")}</dt><dd>{w.checks_passed}</dd></div>
            <div><dt>{t("col.failed")}</dt><dd>{w.checks_failed}{total > 0 && <span className="muted small"> ({pctText(w.fail_rate, 1)})</span>}</dd></div>
            <div><dt>{t("wd.labels")}</dt><dd>{w.labels_total}</dd></div>
            <div><dt>{t("wd.labels7")}</dt><dd>{w.labels_7d}</dd></div>
            <div><dt>{t("wd.openDisp")}</dt><dd>{w.open_disputes}</dd></div>
          </dl>

          <div className="two-col">
            <section className="card" aria-labelledby="h-rec">
              <h2 id="h-rec">{t("wd.recheck")}</h2>
              {w.sagas.length === 0 ? <p className="muted">{t("wd.recheckNone")}</p> : w.sagas.map((s) => <Saga key={s.saga_id} s={s} />)}
            </section>
            <section className="card" aria-labelledby="h-rev">
              <h2 id="h-rev">{t("wd.reviewer")}</h2>
              {w.reviewer ? (
                <dl className="facts plain-facts" data-testid="reviewer-stats">
                  <div><dt>{t("wd.reviewerCalls")}</dt><dd>{w.reviewer.calls}</dd></div>
                  <div><dt>{t("wd.reviewerUpheld")}</dt><dd>{pctText(w.reviewer.upheld_rate, 1)}</dd></div>
                  <div><dt>{t("wd.reviewerLast100")}</dt><dd className={reviewerFlagged(w.reviewer) ? "low-upheld" : ""}>{reviewerFlagged(w.reviewer) && "⚑ "}{pctText(w.reviewer.last100_upheld_rate, 1)}</dd></div>
                  <div><dt>{t("wd.reviewerOver")}</dt><dd>{w.reviewer.overturned}</dd></div>
                </dl>
              ) : <p className="muted">{t("wd.reviewerNone")}</p>}
            </section>
          </div>

          <section className="card" aria-labelledby="h-tl">
            <h2 id="h-tl">{t("wd.timeline")}</h2>
            {hErr && <ErrorBox error={hErr} onRetry={() => setHTick((n) => n + 1)} />}
            {hLoading ? <Skeleton lines={4} /> : timeline.length === 0 ? <p className="muted">{t("wd.timelineEmpty")}</p> : (
              <ol className="timeline" data-testid="timeline">
                {timeline.map((e) => (
                  <li key={e.entry_id} className={`tl-item ${timelineKind(e)}`} data-testid={`tl-${e.kind}`}>
                    <div className="tl-head">
                      <b>{evLabel(e)}{e.action && `: ${t(`wd.action.${e.action}` as never)}`}</b>
                      {(e.from_status || e.to_status) && <span>{t("wd.fromTo", { from: statusLabel(e.from_status), to: statusLabel(e.to_status) })}</span>}
                      {e.saga_kind && <span>{t(e.saga_kind === "probation_recheck" ? "wd.sagaProbation" : "wd.sagaCutoff")}</span>}
                      <span className="muted small">{new Date(e.at).toLocaleString()}</span>
                      {e.admin_id && <span className="muted small mono">{t("wd.by", { admin: shortId(e.admin_id) })}</span>}
                    </div>
                    {e.note && <p className="tl-note"><b>{t("wd.note")}:</b> {e.note}</p>}
                  </li>
                ))}
              </ol>
            )}
            {hNext && <div className="row"><button type="button" className="btn" onClick={older} data-testid="older">{t("wd.loadMore")}</button></div>}
          </section>

          <section className="card" aria-labelledby="h-ck">
            <h2 id="h-ck">{t("wd.checks")}</h2>
            <p className="muted small">{t("wd.checksNote")}</p>
            {hLoading ? <Skeleton lines={3} /> : checks.length === 0 ? <p className="muted">{t("wd.timelineEmpty")}</p> : (
              <ul className="plain">
                {checks.slice(0, 30).map((e) => (
                  <li key={e.entry_id}>
                    <span className={`badge ${e.kind.endsWith("fail") || e.kind.endsWith("overturned") ? "k-review_rejected" : "st-standard"}`}>{evLabel(e)}</span>{" "}
                    <span className="muted small">{new Date(e.at).toLocaleString()}</span>{e.reason && <span className="muted small"> · {e.reason}</span>}
                    {e.task_ref && <span className="mono small muted"> · {shortId(e.task_ref)}</span>}
                  </li>
                ))}
              </ul>
            )}
          </section>

          <div className="two-col">
            <section className="card" aria-labelledby="h-rl">
              <h2 id="h-rl">{t("wd.recent")}</h2>
              {w.recent_labels.length === 0 ? <p className="muted">{t("wd.recentEmpty")}</p> : (
                <ul className="plain">
                  {w.recent_labels.map((l) => (
                    <li key={l.label_id}>
                      <span className={`badge ${l.outcome === "rejected" ? "k-review_rejected" : l.outcome === "corrected" ? "k-recheck_failed" : l.outcome === "approved" ? "st-standard" : ""}`}>{t(`wd.outcome.${l.outcome}` as never)}</span>{" "}
                      <span className="mono small">{shortId(l.task_ref)}</span> <span className="muted small">{formatAge(l.created_at)}</span>
                    </li>
                  ))}
                </ul>
              )}
            </section>
            <section className="card" aria-labelledby="h-disp">
              <h2 id="h-disp">{t("wd.disputes")} ({disputes.loading && !disputes.data ? "…" : mine.length})</h2>
              {disputes.error && <ErrorBox error={disputes.error} onRetry={disputes.reload} />}
              {disputes.loading && !disputes.data ? <Skeleton lines={2} /> : mine.length === 0 && !disputes.error ? <p className="muted">{t("common.none")}</p> : (
                <ul className="plain">
                  {mine.map((d) => (
                    <li key={d.dispute_ref}>
                      <Link href={`/disputes/${encodeURIComponent(d.dispute_ref)}`} className="mono">{shortId(d.dispute_ref)}</Link>{" "}
                      <KindBadge kind={d.kind} /> <span className="muted small">{formatAge(d.created_at)}</span>
                    </li>
                  ))}
                </ul>
              )}
              <p className="muted small">{t("wd.disputesNote")}</p>
            </section>
          </div>
        </>
      )}
      <WorkerActionDialog workerId={id} action={action} onClose={() => setAction(null)} onDone={(r) => { setAction(null); setDone(r); refreshAll(); }} />
    </>
  );
}
