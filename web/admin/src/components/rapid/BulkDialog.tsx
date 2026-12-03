"use client";
// Bulk resolve a filtered group with guardrails: the count and the first 6 pictures come from a dry run first (nothing is
// written), then a required note, the count typed back to confirm, and a hard cap of 200 (docs/plans/ui-stage.md, point 5).
import { useEffect, useRef, useState } from "react";
import { api, ApiError } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import type { CardType, ChoiceId } from "@/lib/rapid/decisions";
import {
  BULK_MAX, bulkChoices, canConfirm, counted, countMismatch, dryRunBody, runBody, validClassPair, validLabeler, type Counted,
} from "@/lib/rapid/bulk";
import type { BulkResult, DecisionCardData } from "@/lib/rapid/types";
import { newKey } from "@/lib/resolve";
import { choiceKey } from "./names";

export { BULK_MAX, bulkChoices };
const TYPES: CardType[] = ["review_reject", "recheck_fail", "gold_fail", "major_fix", "disagreement"];

export function BulkDialog({ onClose, onResolved, initialLabeler, initialClassPair }: { onClose: () => void; onResolved?: () => void; initialLabeler?: string; initialClassPair?: string }) {
  const { t } = useI18n();
  const [kind, setKind] = useState<CardType>("review_reject");
  const [labeler, setLabeler] = useState(initialLabeler ?? "");
  const [classPair, setClassPair] = useState(initialClassPair ?? "");
  const [choice, setChoice] = useState<ChoiceId>("uphold");
  const [found, setFound] = useState<Counted | null>(null);
  const [stale, setStale] = useState(false);
  const [note, setNote] = useState("");
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ tone: "ok" | "err" | "warn"; text: string } | null>(null);
  const key = useRef<string | null>(null);
  const first = useRef<HTMLSelectElement>(null);

  useEffect(() => {
    first.current?.focus();
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); onClose(); } };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const form = { kind, labeler, classPair, choice };
  const choices = bulkChoices(kind);
  const okFilter = validLabeler(labeler) && validClassPair(classPair);
  const forget = () => { setFound(null); setStale(false); };

  /** The dry run: asks the server to count (class pair included) and return the first cards; nothing is changed. */
  async function count(keepMsg = false) {
    setBusy(true); if (!keepMsg) setMsg(null); setTyped("");
    try {
      const res = await api.bulkDryRun(dryRunBody(form));
      setFound(counted(res)); setStale(false);
      key.current = null;
    } catch (e) {
      setFound(null);
      setMsg({ tone: "err", text: e instanceof ApiError ? `${e.status} ${e.code}` : String(e) });
    } finally { setBusy(false); }
  }

  async function run() {
    if (!found) return;
    setBusy(true); setMsg(null);
    key.current ??= newKey(); // one key per confirmed run, reused if the admin presses it again after a failure
    try {
      const res: BulkResult = await api.bulk(runBody(form, note, found.count), key.current);
      setMsg({ tone: res.failed ? "warn" : "ok", text: res.failed ? t("rr.bulk.partial", { n: res.resolved + res.replayed, m: res.failed }) : t("rr.bulk.done", { n: res.resolved + res.replayed }) });
      setFound(null); setNote(""); setTyped(""); key.current = null;
      onResolved?.(); // the queue behind this dialog still holds the cards that were just resolved
    } catch (e) {
      const mm = countMismatch(e);
      if (mm) {
        // the group changed since the dry run: nothing was resolved; the admin counts again before confirming
        setMsg({ tone: "warn", text: t("rr.bulk.changed", { n: mm.now ?? "?" }) });
        setStale(true); key.current = null; setTyped("");
      } else setMsg({ tone: "err", text: e instanceof ApiError ? `${e.status} ${e.code}: ${e.message}` : String(e) });
    } finally { setBusy(false); }
  }

  const thumbs: DecisionCardData[] = found?.thumbs ?? [];
  const canRun = canConfirm({ counted: found, stale, note, typed, busy });
  return (
    <div className="rr-modal" role="dialog" aria-modal="true" aria-label={t("rr.bulk.title")} data-testid="bulk-dialog">
      <div className="rr-sheet wide">
        <h2>{t("rr.bulk.title")}</h2>
        <p className="muted">{t("rr.bulk.intro")}</p>
        <div className="rr-form">
          <label>{t("rr.bulk.kind")}
            <select ref={first} value={kind} onChange={(e) => { const k = e.target.value as CardType; setKind(k); setChoice(bulkChoices(k)[0].id); forget(); }} data-testid="bulk-kind">
              {TYPES.map((k) => <option key={k} value={k}>{t(`rr.type.${k}`)}</option>)}
            </select>
          </label>
          <label>{t("rr.bulk.labeler")}
            <input value={labeler} onChange={(e) => { setLabeler(e.target.value); forget(); }} className="mono" spellCheck={false} aria-invalid={!validLabeler(labeler)} data-testid="bulk-labeler" />
          </label>
          <label>{t("rr.bulk.classPair")}
            <input value={classPair} onChange={(e) => { setClassPair(e.target.value); forget(); }} className="mono" spellCheck={false} placeholder="calf:cow" aria-invalid={!validClassPair(classPair)} data-testid="bulk-classpair" />
          </label>
          <label>{t("rr.bulk.choice")}
            <select value={choice} onChange={(e) => setChoice(e.target.value as ChoiceId)} data-testid="bulk-choice">
              {choices.map((c) => <option key={c.id} value={c.id}>{t(choiceKey({ card_type: kind } as DecisionCardData, c.id))}</option>)}
            </select>
          </label>
          <button type="button" className="btn" disabled={busy || !okFilter} onClick={() => void count()} data-testid="bulk-preview">{t("rr.bulk.preview")}</button>
        </div>

        {found && (
          <div className="rr-bulk-preview" data-testid="bulk-count">
            <p><b>{found.capped ? t("rr.bulk.capped", { max: BULK_MAX }) : found.count === 0 ? t("rr.bulk.none") : t("rr.bulk.count", { n: found.count })}</b></p>
            <div className="rr-thumbs">
              {/* eslint-disable-next-line @next/next/no-img-element */}
              {thumbs.map((c) => <img key={c.card_ref} src={c.asset.image_url ?? ""} alt="" />)}
            </div>
          </div>
        )}

        {found && found.count > 0 && !found.capped && (
          <div className="rr-form">
            <label className="wide">{t("rr.bulk.note")}
              <textarea rows={2} value={note} onChange={(e) => setNote(e.target.value)} maxLength={4000} data-testid="bulk-note" />
            </label>
            <label>{t("rr.bulk.type", { n: found.count })}
              <input value={typed} onChange={(e) => setTyped(e.target.value)} inputMode="numeric" autoComplete="off" data-testid="bulk-type" />
            </label>
            <button type="button" className="btn danger" disabled={!canRun} onClick={() => void run()} data-testid="bulk-run">
              {busy ? t("rr.bulk.running") : t("rr.bulk.run", { n: found.count })}
            </button>
          </div>
        )}
        {msg && <p role="status" className={`callout ${msg.tone === "ok" ? "ok" : msg.tone === "warn" ? "warn" : "err"}`} data-testid="bulk-msg">{msg.text}</p>}
        {stale && <div className="row"><button type="button" className="btn" disabled={busy} onClick={() => void count(true)} data-testid="bulk-recount">{t("rr.bulk.recount")}</button></div>}
        <div className="row"><button type="button" className="btn" onClick={onClose}>{t("rr.bulk.close")}</button></div>
      </div>
    </div>
  );
}
