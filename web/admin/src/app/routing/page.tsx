"use client";
import { DataTable, type Column } from "@/components/DataTable";
import { ErrorBox, Loading, PageHead } from "@/components/bits";
import type { RoutingInfo } from "@/lib/api";
import { useRouting } from "@/lib/hooks";
import { useI18n } from "@/lib/i18n";

export default function RoutingPage() {
  const { t } = useI18n();
  const { data, error, loading, reload, updatedAt } = useRouting();
  const total = data?.shards.reduce((a, s) => a + s.buckets, 0) ?? 0;
  const max = data ? Math.max(1, ...data.shards.map((s) => s.buckets)) : 1;
  const maxPct = total ? Math.round((1000 * max) / total) / 10 : 0;

  const migCols: Column<RoutingInfo["migrations_in_flight"][number]>[] = [
    { id: "id", header: t("routing.id"), value: (m) => m.migration_id, render: (m) => <span className="mono">{m.migration_id.slice(0, 8)}</span> },
    { id: "bucket", header: t("routing.bucket"), value: (m) => m.bucket, numeric: true },
    { id: "src", header: t("routing.source"), value: (m) => m.source_shard },
    { id: "dst", header: t("routing.target"), value: (m) => m.target_shard },
    { id: "phase", header: t("routing.phase"), value: (m) => m.phase },
  ];

  return (
    <>
      <PageHead title={t("routing.title")}>
        {updatedAt && <span className="muted small">{t("common.updated")} {new Date(updatedAt).toLocaleTimeString()}</span>}
        <button type="button" className="btn" onClick={reload}>{t("common.refresh")}</button>
      </PageHead>
      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Loading />}
      {data && (
        <>
          <dl className="facts">
            <div><dt>{t("routing.version")}</dt><dd>{data.routing_version}</dd></div>
            <div><dt>{t("overview.shards")}</dt><dd>{data.shards.length}</dd></div>
            <div><dt>{t("overview.totalBuckets")}</dt><dd>{total.toLocaleString()}</dd></div>
            <div><dt>{t("routing.migrations")}</dt><dd>{data.migrations_in_flight.length}</dd></div>
          </dl>

          <section className="card" aria-labelledby="h-shards">
            <h2 id="h-shards">{t("routing.perShard")}</h2>
            <p className="muted small">{t("routing.skew", { p: maxPct })}</p>
            <div className="table-wrap" role="region" aria-label={t("routing.perShard")} tabIndex={0}>
            <table className="data bars">
              <caption className="sr-only">{t("routing.perShard")}</caption>
              <thead>
                <tr>
                  <th scope="col">{t("col.shard")}</th>
                  <th scope="col">{t("col.state")}</th>
                  <th scope="col" className="num">{t("col.buckets")}</th>
                  <th scope="col">{t("col.share")}</th>
                </tr>
              </thead>
              <tbody>
                {data.shards.map((s) => (
                  <tr key={s.shard_id} className={s.state !== "active" ? "row-attn" : undefined}>
                    <th scope="row" className="mono">{s.shard_id}</th>
                    <td><span className={`badge sh-${s.state}`}>{s.state}</span></td>
                    <td className="num">{s.buckets.toLocaleString()}</td>
                    <td className="bar-td">
                      <div className="bar-cell">
                        <div className="bar" role="img" aria-label={`${s.shard_id}: ${s.buckets} / ${total}`}>
                          <div className="bar-fill" style={{ width: `${(100 * s.buckets) / max}%` }} />
                        </div>
                        <span className="small muted">{total ? ((100 * s.buckets) / total).toFixed(1) : "0.0"}%</span>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
          </section>

          <section className="card" aria-labelledby="h-mig">
            <h2 id="h-mig">{t("routing.migrations")}</h2>
            <DataTable caption={t("routing.migrations")} columns={migCols} rows={data.migrations_in_flight} rowKey={(m) => m.migration_id} empty={t("routing.noMigrations")} />
          </section>
        </>
      )}
    </>
  );
}
