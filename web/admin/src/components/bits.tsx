"use client";
import type { ReactNode } from "react";
import { ApiError, type DisputeKind, type WorkerStatus } from "@/lib/api";
import { useI18n } from "@/lib/i18n";

export function StatusBadge({ status }: { status: WorkerStatus }) {
  const { t } = useI18n();
  return <span className={`badge st-${status}`}>{t(`status.${status}`)}</span>;
}

export function KindBadge({ kind }: { kind: DisputeKind }) {
  const { t } = useI18n();
  return <span className={`badge k-${kind}`}>{t(`kind.${kind}`)}</span>;
}

export function ErrorBox({ error, onRetry }: { error: ApiError; onRetry?: () => void }) {
  const { t } = useI18n();
  const hint =
    error.status === 403 ? t("err.forbidden") : error.status === 503 ? t("err.unavailable") : error.status === 0 ? t("err.network") : "";
  return (
    <div role="alert" className="callout err">
      <strong>{t("common.error")}</strong>
      <div>
        {hint || error.message} <code>{error.status || "—"} {error.code}</code>
      </div>
      {onRetry && (
        <button type="button" className="btn" onClick={onRetry}>
          {t("common.retry")}
        </button>
      )}
    </div>
  );
}

export function NotAvailable({ children }: { children: ReactNode }) {
  const { t } = useI18n();
  return (
    <div className="callout na" role="note">
      <strong>{t("common.notAvailable")}</strong>
      <div>{children}</div>
    </div>
  );
}

export function PageHead({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="page-head">
      <h1>{title}</h1>
      <div className="page-actions">{children}</div>
    </div>
  );
}

/** Skeleton placeholder: `lines` grey bars (shimmer). Announced once as "Loading" for screen readers. */
export function Skeleton({ lines = 3, label }: { lines?: number; label?: string }) {
  const { t } = useI18n();
  return (
    <div role="status" aria-busy="true" className="skel" data-testid="skeleton">
      <span className="sr-only">{label ?? t("common.loading")}</span>
      {Array.from({ length: lines }, (_, i) => (
        <span key={i} className="skel-line" style={{ width: `${92 - ((i * 17) % 40)}%` }} aria-hidden="true" />
      ))}
    </div>
  );
}

/** Skeleton for a table: a header bar and `rows` row bars. */
export function TableSkeleton({ rows = 6 }: { rows?: number }) {
  const { t } = useI18n();
  return (
    <div role="status" aria-busy="true" className="skel skel-table" data-testid="skeleton">
      <span className="sr-only">{t("common.loading")}</span>
      <span className="skel-line head" aria-hidden="true" />
      {Array.from({ length: rows }, (_, i) => <span key={i} className="skel-line row" aria-hidden="true" />)}
    </div>
  );
}

/** Kept for existing pages: now a skeleton instead of plain text. */
export function Loading() {
  return <Skeleton lines={3} />;
}
