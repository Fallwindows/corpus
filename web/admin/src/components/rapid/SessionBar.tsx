"use client";
import Link from "next/link";
import { useI18n } from "@/lib/i18n";
import type { CardType } from "@/lib/rapid/decisions";
import type { QueueFilter, QueueOrder } from "@/lib/rapid/types";

const KINDS: CardType[] = ["disagreement", "review_reject", "major_fix", "recheck_fail", "gold_fail"];

interface Props {
  done: number;
  medianS: number | null;
  remaining: number;
  more: boolean;
  progress: number;
  filter: QueueFilter;
  onFilter: (f: QueueFilter) => void;
  onBulk: () => void;
  onKeys: () => void;
}

export function SessionBar({ done, medianS, remaining, more, progress, filter, onFilter, onBulk, onKeys }: Props) {
  const { t, lang, setLang } = useI18n();
  return (
    <header className="rr-top" data-testid="session-bar">
      <div className="rr-top-row">
        <Link href="/" className="rr-exit" aria-label={t("rr.exit")}>← <span>{t("rr.exit")}</span></Link>
        <strong className="rr-title">{t("rr.title")}</strong>
        <dl className="rr-stats" aria-live="off">
          <div><dt>{t("rr.done")}</dt><dd data-testid="stat-done">{done}</dd></div>
          <div><dt>{t("rr.median")}</dt><dd data-testid="stat-median">{medianS === null ? "—" : t("rr.secPerCard", { s: medianS })}</dd></div>
          <div><dt>{t("rr.left")}</dt><dd data-testid="stat-left">{remaining}{more ? "+" : ""}</dd></div>
        </dl>
        <div className="rr-top-tools">
          <label className="inline">
            <span className="sr-only">{t("rr.order")}</span>
            <select value={filter.order} onChange={(e) => onFilter({ ...filter, order: e.target.value as QueueOrder })} aria-label={t("rr.order")} data-testid="order">
              {(["oldest", "labeler", "class_pair"] as const).map((o) => <option key={o} value={o}>{t(`rr.order.${o}`)}</option>)}
            </select>
          </label>
          <label className="inline">
            <span className="sr-only">{t("rr.kind")}</span>
            <select value={filter.kind ?? ""} onChange={(e) => onFilter({ ...filter, kind: (e.target.value || undefined) as CardType | undefined })} aria-label={t("rr.kind")} data-testid="kind">
              <option value="">{t("rr.kind.all")}</option>
              {KINDS.map((k) => <option key={k} value={k}>{t(`rr.type.${k}`)}</option>)}
            </select>
          </label>
          <button type="button" className="btn" onClick={onBulk} data-testid="bulk-open">{t("rr.bulk")}</button>
          <button type="button" className="btn" onClick={onKeys} aria-keyshortcuts="?" data-testid="keys-open"><kbd>?</kbd> <span>{t("rr.keys")}</span></button>
          <div role="group" aria-label={t("lang.label")} className="seg">
            {(["en", "es"] as const).map((l) => (
              <button key={l} type="button" aria-pressed={lang === l} onClick={() => setLang(l)}>{l.toUpperCase()}</button>
            ))}
          </div>
        </div>
      </div>
      <div className="rr-progress" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(progress * 100)} aria-label={t("rr.done")}>
        <i style={{ width: `${Math.round(progress * 100)}%` }} />
      </div>
    </header>
  );
}
