"use client";
import Link from "next/link";
import { useMemo } from "react";
import { ErrorBox, Loading, PageHead } from "@/components/bits";
import { DISPUTE_KINDS, DISPUTES_LIMIT, WORKER_STATUSES } from "@/lib/api";
import { useDisputes, useRouting } from "@/lib/hooks";
import { useI18n } from "@/lib/i18n";
import { useKnownWorkers } from "@/lib/workers";
import { countBy, formatAge } from "@/lib/util";

export default function Overview() {
  const { t } = useI18n();
  const disputes = useDisputes();
  const routing = useRouting();
  const workers = useKnownWorkers();

  const byKind = useMemo(() => countBy(disputes.data ?? [], (d) => d.kind), [disputes.data]);
  const byStatus = useMemo(() => countBy(workers.rows.filter((r) => r.worker), (r) => r.worker!.status), [workers.rows]);
  const totalBuckets = routing.data?.shards.reduce((a, s) => a + s.buckets, 0) ?? 0;
  const oldest = disputes.data?.[0];

  return (
    <>
      <PageHead title={t("overview.title")}>
        <button type="button" className="btn" onClick={() => { disputes.reload(); routing.reload(); workers.reload(); }}>
          {t("common.refresh")}
        </button>
      </PageHead>

      <section aria-labelledby="o-disp" className="card">
        <h2 id="o-disp"><Link href="/disputes">{t("overview.byKind")}</Link></h2>
        {disputes.error && <ErrorBox error={disputes.error} onRetry={disputes.reload} />}
        {disputes.loading && !disputes.data && <Loading />}
        {disputes.data && (
          <>
            <div className="tiles">
              <div className="tile big">
                <div className="tile-n">{disputes.data.length}{disputes.truncated && "+"}</div>
                <div className="tile-l">{t("overview.openDisputes")}</div>
              </div>
              {DISPUTE_KINDS.map((k) => (
                <Link key={k} href="/disputes" className="tile">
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

      <section aria-labelledby="o-work" className="card">
        <h2 id="o-work"><Link href="/workers">{t("overview.workers")}</Link></h2>
        <p className="muted small">{t("overview.workersNote")}</p>
        <div className="tiles">
          {WORKER_STATUSES.map((s) => (
            <Link key={s} href="/workers" className={`tile ${["probation", "flagged", "cut_off"].includes(s) && (byStatus[s] ?? 0) > 0 ? "attention" : ""}`}>
              <div className="tile-n">{byStatus[s] ?? 0}</div>
              <div className="tile-l">{t(`status.${s}`)}</div>
            </Link>
          ))}
        </div>
      </section>

      <section aria-labelledby="o-route" className="card">
        <h2 id="o-route"><Link href="/routing">{t("overview.routing")}</Link></h2>
        {routing.error && <ErrorBox error={routing.error} onRetry={routing.reload} />}
        {routing.loading && !routing.data && <Loading />}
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
