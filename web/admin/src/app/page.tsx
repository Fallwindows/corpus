"use client";
import Link from "next/link";
import { useMemo } from "react";
import { ErrorBox, PageHead, Skeleton } from "@/components/bits";
import { api, DISPUTE_KINDS, DISPUTES_LIMIT, WORKER_STATUSES } from "@/lib/api";
import { useDisputes, useRouting } from "@/lib/hooks";
import { useI18n } from "@/lib/i18n";
import { countBy, formatAge } from "@/lib/util";
import { useLoad } from "@/lib/useLoad";
import { useCallback } from "react";

export default function Overview() {
  const { t } = useI18n();
  const disputes = useDisputes();
  const routing = useRouting();
  const workersFn = useCallback((sig: AbortSignal) => api.workers({ limit: 200 }, sig), []);
  const workers = useLoad(workersFn);
  const statsFn = useCallback((sig: AbortSignal) => api.statsResolve(sig), []);
  const stats = useLoad(statsFn);

  const byKind = useMemo(() => countBy(disputes.data ?? [], (d) => d.kind), [disputes.data]);
  const byStatus = useMemo(() => countBy(workers.data?.items ?? [], (r) => r.status), [workers.data]);
  const totalBuckets = routing.data?.shards.reduce((a, s) => a + s.buckets, 0) ?? 0;
  const oldest = disputes.data?.[0];

  return (
    <>
      <PageHead title={t("overview.title")}>
        <button type="button" className="btn" onClick={() => { disputes.reload(); routing.reload(); workers.reload(); stats.reload(); }}>
          {t("common.refresh")}
        </button>
      </PageHead>

      <section aria-labelledby="o-disp" className="card">
        <h2 id="o-disp"><Link href="/disputes">{t("overview.byKind")}</Link></h2>
        {disputes.error && <ErrorBox error={disputes.error} onRetry={disputes.reload} />}
        {disputes.loading && !disputes.data && <Skeleton lines={2} />}
        {disputes.data && (
          <>
            <div className="tiles">
              <div className="tile big">
                <div className="tile-n">{disputes.data.length}{disputes.truncated && "+"}</div>
                <div className="tile-l">{t("overview.openDisputes")}</div>
              </div>
              {DISPUTE_KINDS.map((k) => (
                <Link key={k} href={`/disputes?kind=${k}`} className="tile" data-testid={`tile-${k}`}>
                  <div className="tile-n">{byKind[k] ?? 0}</div>
                  <div className="tile-l">{t(`kind.${k}`)}</div>
                </Link>
              ))}
              <div className="tile">
                <div className="tile-n">{oldest ? formatAge(oldest.created_at) : "—"}</div>
                <div className="tile-l">{t("overview.oldest")}</div>
              </div>
            </div>
            {disputes.truncated && <p className="muted small">{t("overview.truncated", { n: DISPUTES_LIMIT })}</p>}
          </>
        )}
      </section>

      <section aria-labelledby="o-rapid" className="card">
        <h2 id="o-rapid"><Link href="/resolve">{t("nav.resolve")}</Link></h2>
        {stats.error && <ErrorBox error={stats.error} onRetry={stats.reload} />}
        <div className="tiles">
          <Link href="/resolve" className="tile big" data-testid="tile-queue">
            <div className="tile-n">{stats.data ? stats.data.queue.total ?? 0 : "—"}</div>
            <div className="tile-l">{t("overview.queueSize")}</div>
          </Link>
          <div className="tile" data-testid="tile-agreement">
            <div className="tile-n">{stats.data?.admin_agreement_rate != null ? `${Math.round(stats.data.admin_agreement_rate * 100)}%` : "—"}</div>
            <div className="tile-l">{t("overview.adminAgreement")}</div>
            <div className="muted small">{t("overview.adminAgreementNote")}</div>
          </div>
          <div className="tile">
            <div className="tile-n">{stats.data?.median_decision_ms != null ? `${(stats.data.median_decision_ms / 1000).toFixed(1)} s` : "—"}</div>
            <div className="tile-l">{t("overview.medianTime")}</div>
          </div>
        </div>
      </section>

      <section aria-labelledby="o-work" className="card">
        <h2 id="o-work"><Link href="/workers">{t("overview.workers")}</Link></h2>
        {workers.error && <ErrorBox error={workers.error} onRetry={workers.reload} />}
        {workers.loading && !workers.data && <Skeleton lines={2} />}
        {workers.data?.next_cursor && <p className="muted small">{t("overview.workersNote")}</p>}
        {workers.data && <div className="tiles">
          {WORKER_STATUSES.map((s) => (
            <Link key={s} href={`/workers?status=${s}`} className={`tile ${["probation", "flagged", "cut_off"].includes(s) && (byStatus[s] ?? 0) > 0 ? "attention" : ""}`}>
              <div className="tile-n">{byStatus[s] ?? 0}{workers.data?.next_cursor && "+"}</div>
              <div className="tile-l">{t(`status.${s}`)}</div>
            </Link>
          ))}
        </div>}
      </section>

      <section aria-labelledby="o-route" className="card">
        <h2 id="o-route"><Link href="/routing">{t("overview.routing")}</Link></h2>
        {routing.error && <ErrorBox error={routing.error} onRetry={routing.reload} />}
        {routing.loading && !routing.data && <Skeleton lines={2} />}
        {routing.data && (
          <div className="tiles">
            <div className="tile"><div className="tile-n">{routing.data.shards.length}</div><div className="tile-l">{t("overview.shards")}</div></div>
            <div className="tile"><div className="tile-n">{totalBuckets.toLocaleString()}</div><div className="tile-l">{t("overview.totalBuckets")}</div></div>
            <div className="tile"><div className="tile-n">{routing.data.routing_version}</div><div className="tile-l">{t("overview.version")}</div></div>
            <div className="tile"><div className="tile-n">{routing.data.migrations_in_flight.length}</div><div className="tile-l">{t("overview.migrations")}</div></div>
          </div>
        )}
      </section>
    </>
  );
}
