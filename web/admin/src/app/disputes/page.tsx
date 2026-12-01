"use client";
import Link from "next/link";
import { useMemo, useState } from "react";
import { DataTable, type Column } from "@/components/DataTable";
import { ErrorBox, KindBadge, Loading, PageHead } from "@/components/bits";
import { DISPUTE_KINDS, DISPUTES_LIMIT, type DisputeKind, type DisputeView } from "@/lib/api";
import { useDisputes } from "@/lib/hooks";
import { useI18n } from "@/lib/i18n";
import { countBy, formatAge, shortId } from "@/lib/util";

export default function DisputesPage() {
  const { t } = useI18n();
  const { data, error, loading, reload, truncated } = useDisputes();
  const [kind, setKind] = useState<DisputeKind | "all">("all");

  const counts = useMemo(() => countBy(data ?? [], (d) => d.kind), [data]);
  const rows = useMemo(() => (data ?? []).filter((d) => kind === "all" || d.kind === kind), [data, kind]);

  const columns: Column<DisputeView>[] = [
    {
      id: "ref",
      header: t("col.ref"),
      value: (d) => d.dispute_ref,
      render: (d) => (
        <Link href={`/disputes/${encodeURIComponent(d.dispute_ref)}`} className="mono">
          {shortId(d.dispute_ref)}
        </Link>
      ),
    },
    { id: "kind", header: t("col.kind"), value: (d) => t(`kind.${d.kind}`), render: (d) => <KindBadge kind={d.kind} /> },
    { id: "age", header: t("col.age"), value: (d) => Date.parse(d.created_at), render: (d) => formatAge(d.created_at), numeric: true },
    { id: "created", header: t("col.created"), value: (d) => d.created_at, render: (d) => new Date(d.created_at).toLocaleString() },
    {
      id: "labeler",
      header: t("col.labeler"),
      value: (d) => d.labeler_id,
      render: (d) =>
        d.labeler_id ? (
          <Link href={`/workers/${d.labeler_id}`} className="mono">
            {shortId(d.labeler_id)}
          </Link>
        ) : (
          "—"
        ),
    },
    { id: "asset", header: t("col.asset"), value: (d) => d.asset_id, render: (d) => <span className="mono">{shortId(d.asset_id)}</span> },
  ];

  return (
    <>
      <PageHead title={t("disputes.title")}>
        <button type="button" className="btn" onClick={reload}>
          {t("common.refresh")}
        </button>
      </PageHead>
      <p className="muted">{t("disputes.intro")}</p>
      <p className="muted small">{t("disputes.eventual")}</p>
      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Loading />}
      {data && (
        <>
          <div role="group" aria-label={t("disputes.kindFilter")} className="chips">
            <button type="button" className="chip" aria-pressed={kind === "all"} onClick={() => setKind("all")}>
              {t("common.all")} <b>{data.length}</b>
            </button>
            {DISPUTE_KINDS.map((k) => (
              <button key={k} type="button" className="chip" aria-pressed={kind === k} onClick={() => setKind(k)}>
                {t(`kind.${k}`)} <b>{counts[k] ?? 0}</b>
              </button>
            ))}
          </div>
          {truncated && <p className="muted small">{t("overview.truncated", { n: DISPUTES_LIMIT })}</p>}
          <DataTable
            caption={t("disputes.title")}
            columns={columns}
            rows={rows}
            rowKey={(d) => d.dispute_ref}
            initialSort={{ col: "age", dir: "asc" }}
            empty={t("disputes.empty")}
          />
        </>
      )}
    </>
  );
}
