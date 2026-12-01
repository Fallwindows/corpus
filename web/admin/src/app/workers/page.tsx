"use client";
import Link from "next/link";
import { useMemo, useState } from "react";
import { DataTable, type Column } from "@/components/DataTable";
import { ErrorBox, Loading, NotAvailable, PageHead, StatusBadge } from "@/components/bits";
import { WORKER_STATUSES, type WorkerStatus } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { useKnownWorkers, type WorkerRow } from "@/lib/workers";
import { countBy, shortId } from "@/lib/util";

const ATTENTION: WorkerStatus[] = ["probation", "flagged", "cut_off"];

export default function WorkersPage() {
  const { t } = useI18n();
  const { rows, loading, disputesError, reload, add, remove } = useKnownWorkers();
  const [status, setStatus] = useState<WorkerStatus | "all">("all");
  const [idInput, setIdInput] = useState("");
  const [bad, setBad] = useState(false);

  const counts = useMemo(() => countBy(rows.filter((r) => r.worker), (r) => r.worker!.status), [rows]);
  const shown = useMemo(
    () => rows.filter((r) => status === "all" || r.worker?.status === status),
    [rows, status],
  );

  const columns: Column<WorkerRow>[] = [
    {
      id: "worker",
      header: t("col.worker"),
      value: (r) => r.id,
      render: (r) => (
        <Link href={`/workers/${r.id}`} className="mono">
          {shortId(r.id)}
        </Link>
      ),
    },
    {
      id: "status",
      header: t("col.status"),
      value: (r) => (r.worker ? t(`status.${r.worker.status}`) : null),
      render: (r) => (r.worker ? <StatusBadge status={r.worker.status} /> : <span className="muted">{r.error?.status === 404 ? t("workers.notFound") : `${r.error?.status} ${r.error?.code}`}</span>),
    },
    {
      id: "flagged",
      header: t("col.flagged"),
      value: (r) => r.worker?.flagged ?? null,
      render: (r) => (r.worker ? (r.worker.flagged ? <span className="flag" title={t("col.flagged")}>⚑<span className="sr-only"> {t("col.flagged")}</span></span> : "–") : "—"),
    },
    { id: "trial", header: t("col.trial"), value: (r) => r.worker?.trial_passes ?? null, numeric: true },
    { id: "passed", header: t("col.passed"), value: (r) => r.worker?.checks_passed ?? null, numeric: true },
    { id: "failed", header: t("col.failed"), value: (r) => r.worker?.checks_failed ?? null, numeric: true },
    {
      id: "source",
      header: t("workers.source"),
      value: (r) => r.source,
      render: (r) => (
        <span>
          {t(r.source === "dispute" ? "workers.source.dispute" : "workers.source.manual")}
          {r.source === "manual" && (
            <button type="button" className="link-btn" onClick={() => remove(r.id)} aria-label={`${t("common.remove")} ${r.id}`}>
              {t("common.remove")}
            </button>
          )}
        </span>
      ),
    },
  ];

  return (
    <>
      <PageHead title={t("workers.title")}>
        <button type="button" className="btn" onClick={reload}>
          {t("common.refresh")}
        </button>
      </PageHead>
      <NotAvailable>{t("workers.na")}</NotAvailable>
      {disputesError && <ErrorBox error={disputesError} onRetry={reload} />}

      <form
        className="row add-form"
        onSubmit={(e) => {
          e.preventDefault();
          const ok = add(idInput);
          setBad(!ok);
          if (ok) setIdInput("");
        }}
      >
        <label htmlFor="wid">{t("workers.addLabel")}</label>
        <input
          id="wid"
          className="mono"
          value={idInput}
          placeholder={t("workers.addPlaceholder")}
          spellCheck={false}
          aria-invalid={bad}
          aria-describedby={bad ? "wid-err" : undefined}
          onChange={(e) => setIdInput(e.target.value)}
        />
        <button type="submit" className="btn primary">
          {t("common.add")}
        </button>
        {bad && (
          <span id="wid-err" role="alert" className="err-text">
            {t("workers.badId")}
          </span>
        )}
      </form>

      <div role="group" aria-label={t("workers.statusFilter")} className="chips">
        <button type="button" className="chip" aria-pressed={status === "all"} onClick={() => setStatus("all")}>
          {t("common.all")} <b>{rows.length}</b>
        </button>
        {WORKER_STATUSES.map((s) => (
          <button
            key={s}
            type="button"
            className={`chip ${ATTENTION.includes(s) && (counts[s] ?? 0) > 0 ? "attention" : ""}`}
            aria-pressed={status === s}
            onClick={() => setStatus(s)}
          >
            {t(`status.${s}`)} <b>{counts[s] ?? 0}</b>
          </button>
        ))}
      </div>

      {loading && rows.length === 0 ? (
        <Loading />
      ) : (
        <DataTable
          caption={t("workers.title")}
          columns={columns}
          rows={shown}
          rowKey={(r) => r.id}
          rowClass={(r) => (r.worker && (ATTENTION.includes(r.worker.status) || r.worker.flagged) ? `row-${r.worker.status}` : undefined)}
          initialSort={{ col: "status", dir: "asc" }}
          empty={t("workers.empty")}
        />
      )}
    </>
  );
}
