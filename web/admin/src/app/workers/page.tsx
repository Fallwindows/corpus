"use client";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { DataTable, type Column } from "@/components/DataTable";
import { ErrorBox, PageHead, StatusBadge, TableSkeleton } from "@/components/bits";
import { api, ApiError, WORKER_STATUSES, type WorkerStatus } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { COUNTRIES, pctText, reviewerFlagged, sagaProgress, type WorkerListItem } from "@/lib/workers";
import { formatAge } from "@/lib/util";

const ATTENTION: WorkerStatus[] = ["probation", "flagged", "cut_off"];

export default function WorkersPage() {
  const { t } = useI18n();
  const [status, setStatus] = useState<WorkerStatus | "">("");
  const [country, setCountry] = useState("");
  const [flagged, setFlagged] = useState(false);
  const [qInput, setQInput] = useState("");
  const [q, setQ] = useState("");
  const [rows, setRows] = useState<WorkerListItem[]>([]);
  const [next, setNext] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [more, setMore] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    const st = new URLSearchParams(window.location.search).get("status");
    if (st && (WORKER_STATUSES as readonly string[]).includes(st)) setStatus(st as WorkerStatus);
  }, []);
  useEffect(() => { const h = setTimeout(() => setQ(qInput.trim()), 300); return () => clearTimeout(h); }, [qInput]);

  const query = useCallback((cursor?: string) => ({ status: status || undefined, country: country || undefined, flagged: flagged || undefined, q: q || undefined, limit: 50, cursor }), [status, country, flagged, q]);

  useEffect(() => {
    const c = new AbortController();
    setLoading(true); setError(null);
    api.workers(query(), c.signal).then(
      (p) => { if (c.signal.aborted) return; setRows(p.items); setNext(p.next_cursor); setLoading(false); },
      (e) => { if (c.signal.aborted) return; setError(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e))); setLoading(false); },
    );
    return () => c.abort();
  }, [query, tick]);

  async function loadMore() {
    if (!next) return;
    setMore(true);
    try {
      const p = await api.workers(query(next));
      setRows((r) => [...r, ...p.items.filter((x) => !r.some((y) => y.worker_id === x.worker_id))]);
      setNext(p.next_cursor);
    } catch (e) {
      setError(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e)));
    } finally {
      setMore(false);
    }
  }

  const columns: Column<WorkerListItem>[] = [
    {
      id: "name", header: t("wl.col.name"), value: (r) => r.display_name,
      render: (r) => (
        <span>
          <Link href={`/workers/${r.worker_id}`} className="strong">{r.display_name}</Link>
          {r.flagged && <span className="flag" title={t("wl.flag")}> ⚑<span className="sr-only"> {t("wl.flag")}</span></span>}
          <div className="mono small muted">{r.worker_id.slice(0, 8)}</div>
        </span>
      ),
    },
    { id: "country", header: t("wl.col.country"), value: (r) => r.country },
    { id: "status", header: t("wl.col.status"), value: (r) => t(`status.${r.status}`), render: (r) => <StatusBadge status={r.status} /> },
    { id: "checks", header: t("wl.col.checks"), value: (r) => r.checks_passed + r.checks_failed, numeric: true, render: (r) => `${r.checks_passed} / ${r.checks_failed}` },
    { id: "fail", header: t("wl.col.fail"), value: (r) => r.fail_rate, numeric: true, render: (r) => pctText(r.fail_rate, 1) },
    {
      id: "upheld", header: t("wl.col.upheld"), numeric: true, value: (r) => r.reviewer?.last100_upheld_rate ?? null,
      render: (r) => r.reviewer
        ? (reviewerFlagged(r.reviewer)
          ? <span className="low-upheld" title={t("wl.upheldLow")} data-testid="upheld-low">⚑ {pctText(r.reviewer.last100_upheld_rate)}<span className="sr-only"> {t("wl.upheldLow")}</span></span>
          : pctText(r.reviewer.last100_upheld_rate))
        : "—",
    },
    {
      id: "recheck", header: t("wl.col.recheck"), value: (r) => (r.saga ? sagaProgress(r.saga).pct : null), numeric: true,
      render: (r) => { if (!r.saga) return "—"; const p = sagaProgress(r.saga); return t("wl.recheck", { done: p.done, total: p.total }); },
    },
    { id: "joined", header: t("wl.col.joined"), value: (r) => Date.parse(r.created_at), numeric: true, render: (r) => formatAge(r.created_at) },
  ];

  return (
    <>
      <PageHead title={t("wl.title")}>
        <button type="button" className="btn" onClick={() => setTick((n) => n + 1)}>{t("common.refresh")}</button>
      </PageHead>

      <div className="filters">
        <label className="fld grow">
          <span className="sr-only">{t("wl.search")}</span>
          <input type="search" value={qInput} placeholder={t("wl.search")} onChange={(e) => setQInput(e.target.value)} data-testid="worker-search" />
        </label>
        <label className="fld">
          <span className="sr-only">{t("wl.country")}</span>
          <select value={country} onChange={(e) => setCountry(e.target.value)} data-testid="worker-country" aria-label={t("wl.country")}>
            <option value="">{t("wl.countryAll")}</option>
            {COUNTRIES.map((c) => <option key={c} value={c}>{c}</option>)}
          </select>
        </label>
        <label className="chk"><input type="checkbox" checked={flagged} onChange={(e) => setFlagged(e.target.checked)} /> {t("wl.flaggedOnly")}</label>
      </div>

      <div role="group" aria-label={t("workers.statusFilter")} className="chips">
        <button type="button" className="chip" aria-pressed={status === ""} onClick={() => setStatus("")}>{t("common.all")}</button>
        {WORKER_STATUSES.map((s) => (
          <button key={s} type="button" className={`chip ${ATTENTION.includes(s) ? "attention-chip" : ""}`} aria-pressed={status === s} onClick={() => setStatus(s)} data-testid={`status-${s}`}>
            {t(`status.${s}`)}
          </button>
        ))}
      </div>
      <p className="muted small">{t("wl.upheldNote")}</p>

      {error && <ErrorBox error={error} onRetry={() => setTick((n) => n + 1)} />}
      {loading ? <TableSkeleton rows={8} /> : (
        <>
          <DataTable
            caption={t("wl.title")} columns={columns} rows={rows} rowKey={(r) => r.worker_id}
            rowClass={(r) => [ATTENTION.includes(r.status) || r.flagged ? `row-${r.status}` : "", reviewerFlagged(r.reviewer) ? "row-lowupheld" : ""].filter(Boolean).join(" ") || undefined}
            initialSort={{ col: "joined", dir: "desc" }} empty={t("wl.empty")}
          />
          <div className="row">
            <span className="muted small" role="status">{t("wl.shown", { n: rows.length })}</span>
            {next && <button type="button" className="btn" onClick={loadMore} disabled={more} data-testid="load-more">{more ? t("common.loadingMore") : t("wl.more")}</button>}
          </div>
        </>
      )}
    </>
  );
}
