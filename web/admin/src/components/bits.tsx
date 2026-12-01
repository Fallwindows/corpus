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

export function Loading() {
  const { t } = useI18n();
  return (
    <p role="status" className="muted">
      {t("common.loading")}
    </p>
  );
}
