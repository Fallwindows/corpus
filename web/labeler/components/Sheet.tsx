"use client";

import { useEffect, useId, useRef, type ReactNode } from "react";
import { useApp } from "./AppProvider";
import s from "./Sheet.module.css";

/**
 * A modal bottom sheet (phones) that becomes a centred dialog ("dialog") or a right-hand drawer
 * ("drawer") on wide screens. Built on <dialog>.showModal(): focus is trapped and restored, Esc
 * closes it, the page behind is inert. While open it carries data-sheet-open so the editors'
 * keyboard shortcuts stay out of the way.
 */
export function Sheet({ open, onClose, title, children, footer, variant = "dialog", testId, tone }: {
  open: boolean; onClose: () => void; title: ReactNode; children?: ReactNode; footer?: ReactNode;
  variant?: "dialog" | "drawer"; testId?: string; tone?: "warn" | "info";
}) {
  const { t } = useApp();
  const ref = useRef<HTMLDialogElement>(null);
  const titleId = useId();

  useEffect(() => {
    const d = ref.current;
    if (!d) return;
    if (open && !d.open) {
      try { d.showModal(); } catch { d.setAttribute("open", ""); }
    } else if (!open && d.open) d.close();
  }, [open]);

  return (
    <dialog
      ref={ref}
      className={`${s.sheet} ${variant === "drawer" ? s.drawer : s.dialog}`}
      aria-labelledby={titleId}
      onCancel={(e) => { e.preventDefault(); onClose(); }}
      onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}
      data-testid={testId}
      data-sheet-open={open ? "" : undefined}
    >
      {open && (
        <div className={s.panel}>
          <span className={s.grip} aria-hidden="true" />
          <header className={s.head}>
            {tone && <span className={`${s.icon} ${s[tone]}`} aria-hidden="true">{tone === "warn" ? "!" : "i"}</span>}
            <h2 id={titleId} className={s.title}>{title}</h2>
            <button type="button" className={s.x} onClick={onClose} aria-label={t("close")} data-testid="sheet-close">
              <svg width="20" height="20" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" /></svg>
            </button>
          </header>
          <div className={s.body}>{children}</div>
          {footer && <footer className={s.foot}>{footer}</footer>}
        </div>
      )}
    </dialog>
  );
}
