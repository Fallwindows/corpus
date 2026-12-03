"use client";
import { useEffect, useRef, type ReactNode } from "react";
import { useI18n } from "@/lib/i18n";

/** Modal confirm built on <dialog> (focus trap and Escape come with it). The body says what will happen. */
export function ConfirmDialog({
  open, title, children, confirmLabel, danger, busy, confirmDisabled, onConfirm, onCancel, testId = "confirm-dialog",
}: {
  open: boolean; title: string; children: ReactNode; confirmLabel: string; danger?: boolean; busy?: boolean;
  confirmDisabled?: boolean; onConfirm: () => void; onCancel: () => void; testId?: string;
}) {
  const { t } = useI18n();
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) d.showModal();
    if (!open && d.open) d.close();
  }, [open]);
  return (
    <dialog ref={ref} className="dlg" data-testid={testId} aria-labelledby={`${testId}-t`}
      onCancel={(e) => { e.preventDefault(); if (!busy) onCancel(); }}>
      {open && (
        <form method="dialog" onSubmit={(e) => { e.preventDefault(); if (!confirmDisabled && !busy) onConfirm(); }}>
          <h2 id={`${testId}-t`}>{title}</h2>
          <div className="dlg-body">{children}</div>
          <div className="dlg-actions">
            <button type="button" className="btn" onClick={onCancel} disabled={busy} data-testid={`${testId}-cancel`}>{t("detail.cancel")}</button>
            <button type="submit" className={`btn ${danger ? "danger" : "primary"}`} disabled={confirmDisabled || busy} data-testid={`${testId}-ok`}>
              {busy ? t("detail.sending") : confirmLabel}
            </button>
          </div>
        </form>
      )}
    </dialog>
  );
}
