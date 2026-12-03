"use client";
import { useI18n } from "@/lib/i18n";
import type { Toast } from "@/lib/rapid/useRapid";
import { UNDO_MS, type Pending } from "@/lib/rapid/undoWindow";

interface Props {
  latest: Pending<unknown> | null;
  count: number;
  onUndo: () => void;
  toasts: Toast[];
  onDismiss: (id: number) => void;
}

export function Toasts({ latest, count, onUndo, toasts, onDismiss }: Props) {
  const { t } = useI18n();
  return (
    <div className="rr-toasts" aria-live="polite" data-testid="toasts">
      {latest && (
        <div className="rr-toast undo" key={latest.key} role="status" data-testid="undo-toast">
          <div className="rr-toast-main">
            <b>{t("rr.toast.resolved")}</b>
            {count > 1 && <span className="muted"> ×{count}</span>}
            <span className="rr-toast-sub">{t("rr.toast.resolvedNote", { s: UNDO_MS / 1000 })}</span>
          </div>
          <button type="button" className="btn" onClick={onUndo} tabIndex={-1}><kbd>Z</kbd> {t("rr.undo")}</button>
          <i className="rr-countdown" style={{ animationDuration: `${UNDO_MS}ms` }} />
        </div>
      )}
      {toasts.map((x) => (
        <div key={x.id} className={`rr-toast ${x.tone}`} role={x.tone === "error" ? "alert" : "status"} data-testid={`toast-${x.tone}`}>
          <div className="rr-toast-main">{x.text}</div>
          {x.action && <button type="button" className="btn" onClick={() => { x.action!.run(); onDismiss(x.id); }}>{x.action.label}</button>}
          {x.tone === "error" && <button type="button" className="link-btn" onClick={() => onDismiss(x.id)} aria-label={t("rr.cancel")}>×</button>}
        </div>
      ))}
    </div>
  );
}
