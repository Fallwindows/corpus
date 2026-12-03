"use client";
import { useEffect, useRef } from "react";
import { useI18n, type Key } from "@/lib/i18n";

const ROWS: [string, Key][] = [
  ["1 2 3 4 · R A C G", "rr.keys.choices"],
  ["Enter", "rr.keys.enter"],
  ["⇧1 … ⇧9", "rr.keys.reasons"],
  ["N", "rr.keys.note"],
  ["S", "rr.keys.skip"],
  ["D", "rr.keys.detail"],
  ["Z", "rr.keys.undo"],
  ["Space", "rr.keys.space"],
  ["O", "rr.keys.overlay"],
  ["F", "rr.keys.fit"],
  ["+ / −", "rr.keys.zoom"],
  ["I", "rr.keys.context"],
];

export function ShortcutSheet({ onClose }: { onClose: () => void }) {
  const { t } = useI18n();
  const ref = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    ref.current?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape" || e.key === "?") { e.preventDefault(); onClose(); } };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="rr-modal" role="dialog" aria-modal="true" aria-label={t("rr.keys.title")} data-testid="shortcut-sheet" onClick={onClose}>
      <div className="rr-sheet" onClick={(e) => e.stopPropagation()}>
        <h2>{t("rr.keys.title")}</h2>
        <dl className="rr-keylist">
          {ROWS.map(([k, d]) => (<div key={k}><dt><kbd>{k}</kbd></dt><dd>{t(d)}</dd></div>))}
        </dl>
        <button ref={ref} type="button" className="btn primary" onClick={onClose}>{t("rr.keys.close")}</button>
      </div>
    </div>
  );
}
