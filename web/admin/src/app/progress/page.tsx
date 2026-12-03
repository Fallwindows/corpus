"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { VendorSection } from "@/components/progress/Sections";
import { ErrorBox, PageHead, Skeleton } from "@/components/bits";
import { api } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { DAY_CHOICES, DEFAULT_DAYS, REFRESH_MS, orderVendors } from "@/lib/progress";
import { useLoad } from "@/lib/useLoad";

export default function ProgressPage() {
  const { t } = useI18n();
  const [days, setDays] = useState<number>(DEFAULT_DAYS);
  const fn = useCallback((s: AbortSignal) => api.progress(days, undefined, s), [days]);
  const { data, error, loading, reload } = useLoad(fn);

  // 30 s auto refresh while the tab is visible (the same rule as the disputes page)
  useEffect(() => {
    const iv = setInterval(() => { if (document.visibilityState === "visible") reload(); }, REFRESH_MS);
    return () => clearInterval(iv);
  }, [reload]);

  const vendors = useMemo(() => orderVendors(data?.vendors ?? []), [data]);
  const empty = data && vendors.every((v) => v.projects.length === 0);

  return (
    <>
      <PageHead title={t("pg.title")}>
        <label className="inline">
          <span className="sr-only">{t("pg.days")}</span>
          <select value={days} onChange={(e) => setDays(Number(e.target.value))} aria-label={t("pg.days")} data-testid="days">
            {DAY_CHOICES.map((n) => <option key={n} value={n}>{t("pg.days.n", { n })}</option>)}
          </select>
        </label>
        <button type="button" className="btn" onClick={reload} data-testid="refresh">{t("common.refresh")}</button>
      </PageHead>
      <p className="muted">{t("pg.intro")}</p>
      {data?.cached && <p className="muted small" data-testid="cached">{t("pg.updated", { time: new Date(data.generated_at).toLocaleTimeString() })}</p>}

      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Skeleton lines={6} />}
      {empty && <p className="callout" data-testid="empty">{t("pg.empty")}</p>}
      <div aria-busy={loading && !!data}>
        {vendors.map((v, i) => <VendorSection key={v.vendor ?? "~none"} v={v} index={i} />)}
      </div>
    </>
  );
}
