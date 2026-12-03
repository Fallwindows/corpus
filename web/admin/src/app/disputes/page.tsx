"use client";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useMemo, useState } from "react";
import { DataTable, type Column } from "@/components/DataTable";
import { ErrorBox, KindBadge, Loading, PageHead } from "@/components/bits";
import { api, DISPUTE_KINDS, DISPUTES_LIMIT, type DisputeKind } from "@/lib/api";
import { useDisputes } from "@/lib/hooks";
import { useI18n } from "@/lib/i18n";
import type { DisputeViewFull } from "@/lib/rapid/types";
import { useLoad } from "@/lib/useLoad";
import { countBy, formatAge, shortId } from "@/lib/util";

const PAGE = 25;
const REFRESH_MS = 30_000;
/** dispute kind -> the Rapid Resolve card type that holds exactly that kind (review_rejected has two) */
const CARD_FOR_KIND: Partial<Record<DisputeKind, string>> = {
  consensus_disagreement: "disagreement", recheck_failed: "recheck_fail", gold_failed: "gold_fail", review_rejected: "review_reject",
};

export default function DisputesPage() {
  return (
    <Suspense fallback={null}>
      <Disputes />
    </Suspense>
  );
}

function Disputes() {
  const { t } = useI18n();
  const router = useRouter();
  const sp = useSearchParams();
  const kindParam = sp.get("kind");
  const kind: DisputeKind | "all" = (DISPUTE_KINDS as readonly string[]).includes(kindParam ?? "") ? (kindParam as DisputeKind) : "all";
  const tab: "open" | "resolved" = sp.get("tab") === "resolved" ? "resolved" : "open";
  const [page, setPage] = useState(0);
  const [cursors, setCursors] = useState<(string | null)[]>([null]); // resolved: cursor of each page seen

  const setParams = useCallback((next: { tab?: string; kind?: string }) => {
    const q = new URLSearchParams(sp.toString());
    for (const [k, v] of Object.entries(next)) { if (!v || v === "all" || v === "open") q.delete(k); else q.set(k, v); }
    setPage(0); setCursors([null]);
    router.replace(`/disputes${q.size ? `?${q}` : ""}`);
  }, [router, sp]);

  // ---- open: the whole list (up to 1000) so the counts per kind are real; paging is local ----
  const open = useDisputes();
  const counts = useMemo(() => countBy(open.data ?? [], (d) => d.kind), [open.data]);
  const openRows = useMemo(() => (open.data ?? []).filter((d) => kind === "all" || d.kind === kind), [open.data, kind]);

  // ---- resolved: keyset pages from the server ----
  const cursor = cursors[page] ?? null;
  const fn = useCallback((s: AbortSignal) => api.disputesResolved(PAGE, cursor, kind === "all" ? null : kind, s), [cursor, kind]);
  const resolved = useLoad(fn);
  useEffect(() => {
    if (resolved.data && page === cursors.length - 1 && resolved.data.next_cursor) setCursors((c) => [...c, resolved.data!.next_cursor]);
  }, [resolved.data, page, cursors.length]);

  // ---- 30 s auto refresh while the tab is visible ----
  const reloadOpen = open.reload, reloadResolved = resolved.reload;
  useEffect(() => {
    const iv = setInterval(() => {
      if (document.visibilityState !== "visible") return;
      if (tab === "open") reloadOpen(); else reloadResolved();
    }, REFRESH_MS);
    return () => clearInterval(iv);
  }, [tab, reloadOpen, reloadResolved]);

  const linkRef = (d: DisputeViewFull) => (
    <Link href={`/disputes/${encodeURIComponent(d.dispute_ref)}`} className="mono">{shortId(d.dispute_ref)}</Link>
  );
  const labelerCell = (d: DisputeViewFull) =>
    d.labeler_id ? <Link href={`/workers/${d.labeler_id}`} className="mono">{shortId(d.labeler_id)}</Link> : "—";

  const common: Column<DisputeViewFull>[] = [
    { id: "ref", header: t("col.ref"), value: (d) => d.dispute_ref, render: linkRef },
    { id: "kind", header: t("col.kind"), value: (d) => t(`kind.${d.kind}`), render: (d) => <KindBadge kind={d.kind} /> },
  ];
  const openCols: Column<DisputeViewFull>[] = [
    ...common,
    { id: "age", header: t("col.age"), value: (d) => Date.parse(d.created_at), render: (d) => formatAge(d.created_at), numeric: true },
    { id: "created", header: t("col.created"), value: (d) => d.created_at, render: (d) => new Date(d.created_at).toLocaleString() },
    { id: "labeler", header: t("col.labeler"), value: (d) => d.labeler_id, render: labelerCell },
    { id: "asset", header: t("col.asset"), value: (d) => d.asset_id, render: (d) => <span className="mono">{shortId(d.asset_id)}</span> },
  ];
  const doneCols: Column<DisputeViewFull>[] = [
    ...common,
    { id: "resolved", header: t("disputes.resolvedAt"), value: (d) => d.resolved_at ?? "", render: (d) => (d.resolved_at ? new Date(d.resolved_at).toLocaleString() : "—") },
    { id: "choice", header: t("disputes.choice"), value: (d) => d.choice ?? "", render: (d) => d.choice ?? d.resolution ?? "—" },
    { id: "mode", header: "mode", value: (d) => d.mode ?? "", render: (d) => d.mode ?? "—" },
    { id: "labeler", header: t("col.labeler"), value: (d) => d.labeler_id, render: labelerCell },
  ];

  const pages = Math.max(1, Math.ceil(openRows.length / PAGE));
  const curPage = Math.min(page, pages - 1);
  const shown = openRows.slice(curPage * PAGE, curPage * PAGE + PAGE);
  const rapidHref = kind !== "all" && CARD_FOR_KIND[kind] ? `/resolve?kind=${CARD_FOR_KIND[kind]}` : "/resolve";
  const reload = tab === "open" ? open.reload : resolved.reload;

  return (
    <>
      <PageHead title={t("disputes.title")}>
        <Link href={rapidHref} className="btn primary" data-testid="rapid-cta">{t("disputes.rapidCta")}</Link>
        <button type="button" className="btn" onClick={reload}>{t("common.refresh")}</button>
      </PageHead>
      <p className="muted">{t("disputes.intro")}</p>
      <p className="muted small">{t("disputes.eventual")} {t("disputes.auto")}.</p>

      <div role="tablist" aria-label={t("disputes.title")} className="chips tabs">
        <button type="button" role="tab" className="chip" aria-selected={tab === "open"} onClick={() => setParams({ tab: "open" })} data-testid="tab-open">
          {t("disputes.open")} <b>{open.data ? open.data.length : "…"}{open.truncated && "+"}</b>
        </button>
        <button type="button" role="tab" className="chip" aria-selected={tab === "resolved"} onClick={() => setParams({ tab: "resolved" })} data-testid="tab-resolved">
          {t("disputes.resolved")}
        </button>
      </div>

      <div role="group" aria-label={t("disputes.kindFilter")} className="chips">
        <button type="button" className="chip" aria-pressed={kind === "all"} onClick={() => setParams({ kind: "all" })}>
          {t("common.all")}{tab === "open" && open.data && <b>{open.data.length}</b>}
        </button>
        {DISPUTE_KINDS.map((k) => (
          <button key={k} type="button" className="chip" aria-pressed={kind === k} onClick={() => setParams({ kind: k })}>
            {t(`kind.${k}`)}{tab === "open" && open.data && <b>{counts[k] ?? 0}</b>}
          </button>
        ))}
      </div>

      {tab === "open" && (
        <>
          {open.error && <ErrorBox error={open.error} onRetry={open.reload} />}
          {open.loading && !open.data && <Loading />}
          {open.data && (
            <>
              {open.truncated && <p className="muted small">{t("overview.truncated", { n: DISPUTES_LIMIT })}</p>}
              <DataTable
                caption={t("disputes.title")}
                columns={openCols}
                rows={shown}
                rowKey={(d) => d.dispute_ref}
                initialSort={{ col: "age", dir: "asc" }}
                empty={t("disputes.empty")}
              />
              <Pager page={curPage} hasNext={curPage < pages - 1} onPage={setPage} />
            </>
          )}
        </>
      )}

      {tab === "resolved" && (
        <>
          {resolved.error && <ErrorBox error={resolved.error} onRetry={resolved.reload} />}
          {resolved.loading && !resolved.data && <Loading />}
          {resolved.data && (
            <>
              <DataTable
                caption={t("disputes.resolved")}
                columns={doneCols}
                rows={resolved.data.items as DisputeViewFull[]}
                rowKey={(d) => d.dispute_ref}
                empty={t("common.noRows")}
              />
              <Pager page={page} hasNext={!!resolved.data.next_cursor} onPage={setPage} />
            </>
          )}
        </>
      )}
    </>
  );
}

function Pager({ page, hasNext, onPage }: { page: number; hasNext: boolean; onPage: (n: number) => void }) {
  const { t } = useI18n();
  return (
    <nav className="pager" aria-label="Pages" data-testid="pager">
      <button type="button" className="btn" disabled={page <= 0} onClick={() => onPage(page - 1)}>{t("disputes.prev")}</button>
      <span>{t("disputes.page", { p: page + 1 })}</span>
      <button type="button" className="btn" disabled={!hasNext} onClick={() => onPage(page + 1)}>{t("disputes.next")}</button>
    </nav>
  );
}
