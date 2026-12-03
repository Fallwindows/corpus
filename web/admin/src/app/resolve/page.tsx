"use client";
// Rapid Resolve: one decision card at a time, keyboard first (docs/plans/ui-stage.md, "Rapid Resolve").
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { BulkDialog } from "@/components/rapid/BulkDialog";
import { CardStage, Legend, type Overlay } from "@/components/rapid/CardStage";
import { ChoiceBar } from "@/components/rapid/ChoiceBar";
import { ContextStrip, ReviewerSays } from "@/components/rapid/ContextStrip";
import { SessionBar } from "@/components/rapid/SessionBar";
import { ShortcutSheet } from "@/components/rapid/ShortcutSheet";
import { TagsPanel } from "@/components/rapid/TagsPanel";
import { Toasts } from "@/components/rapid/Toasts";
import { choiceKey, slotKey } from "@/components/rapid/names";
import { ErrorBox } from "@/components/bits";
import { WorkerActionDialog } from "@/components/workers/WorkerActionDialog";
import { useI18n } from "@/lib/i18n";
import type { CardType, ChoiceId } from "@/lib/rapid/decisions";
import { REASON_CHIPS } from "@/lib/rapid/decisions";
import { enterChoice } from "@/lib/rapid/suggestion";
import type { QueueFilter, QueueOrder } from "@/lib/rapid/types";
import { useRapid } from "@/lib/rapid/useRapid";
import { sidesOf } from "@/lib/rapid/view";

const ORDERS: QueueOrder[] = ["oldest", "labeler", "class_pair"];
const KINDS: CardType[] = ["disagreement", "review_reject", "major_fix", "recheck_fail", "gold_fail"];
const SWIPE_PX = 70;

interface Aux { ref: string; reasons: string[]; note: string; noteOpen: boolean; noteFor: ChoiceId | null }
const emptyAux = (ref: string): Aux => ({ ref, reasons: [], note: "", noteOpen: false, noteFor: null });

export default function ResolvePage() {
  return (
    <Suspense fallback={null}>
      <Rapid />
    </Suspense>
  );
}

function Rapid() {
  const { t } = useI18n();
  const router = useRouter();
  const sp = useSearchParams();
  const [filter, setFilter] = useState<QueueFilter>(() => {
    const o = sp.get("order") as QueueOrder | null;
    const k = sp.get("kind") as CardType | null;
    return {
      order: o && ORDERS.includes(o) ? o : "oldest",
      kind: k && KINDS.includes(k) ? k : undefined,
      labeler_id: sp.get("labeler_id") || undefined,
      project_id: sp.get("project_id") || undefined,
    };
  });
  const r = useRapid(filter);
  const card = r.current;

  const [overlay, setOverlay] = useState<Overlay>("both");
  const [flip, setFlip] = useState(false);
  const [ctxOpen, setCtxOpen] = useState(false);
  const [sheet, setSheet] = useState(false);
  const [bulk, setBulk] = useState(false);
  const [probFor, setProbFor] = useState<string | null>(null);
  const [probDone, setProbDone] = useState(false);
  const runKey = r.runEnd ? `${r.runEnd.labelerId}:${r.runEnd.count}` : "";
  useEffect(() => setProbDone(false), [runKey]);
  const [tab, setTab] = useState<"image" | "context">("image");
  const [auxState, setAux] = useState<Aux>(emptyAux(""));
  const aux = card && auxState.ref === card.card_ref ? auxState : emptyAux(card?.card_ref ?? "");
  const noteInput = useRef<HTMLInputElement>(null);

  const sides = card ? sidesOf(card) : null;
  const twoSided = !!sides?.second;

  const pick = useCallback((id: ChoiceId, noteOverride?: string) => {
    if (!card) return;
    const note = noteOverride ?? aux.note;
    const out = r.choose(id, { reasons: aux.reasons, note });
    if (out === "need_note") {
      setAux({ ...aux, ref: card.card_ref, noteOpen: true, noteFor: id });
      setTimeout(() => noteInput.current?.focus(), 0);
    }
  }, [card, aux, r]);

  // ---- keyboard ---------------------------------------------------------------------------------------------
  const kb = useRef({ pick, card, aux, r, overlay, twoSided });
  kb.current = { pick, card, aux, r, overlay, twoSided };
  const modal = sheet || bulk;
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const el = e.target as HTMLElement | null;
      if (el?.closest("input,textarea,select,[contenteditable]")) return;
      if (modal) return; // the dialogs handle their own keys
      const { card: c, aux: a, r: rr } = kb.current;
      // a focused button must never be activated by Space / Enter: those are Flip and Accept here
      if ((e.key === " " || e.key === "Enter") && el?.tagName === "BUTTON") e.preventDefault();
      if (e.key === " ") { e.preventDefault(); if (!e.repeat && kb.current.twoSided) setFlip(true); return; }
      if (e.repeat) return;
      if (e.key === "?") { setSheet(true); return; }
      if (e.shiftKey && /^Digit[1-9]$/.test(e.code)) {
        if (!c) return;
        const id = REASON_CHIPS[Number(e.code.slice(5)) - 1];
        if (!id) return;
        setAux({ ...a, ref: c.card_ref, reasons: a.reasons.includes(id) ? a.reasons.filter((x) => x !== id) : [...a.reasons, id] });
        return;
      }
      if (e.shiftKey) return;
      const k = e.key.toUpperCase();
      if (k === "Z") { e.preventDefault(); rr.undo(); return; }
      if (!c) return;
      if (k === "ENTER") { const id = enterChoice(c); if (id) kb.current.pick(id as ChoiceId); return; }
      if (k === "S") { rr.skip(); return; }
      if (k === "D") { router.push(`/disputes/${encodeURIComponent(c.dispute_refs[0])}`); return; }
      if (k === "O") { if (kb.current.twoSided) setOverlay((o) => (o === "both" ? "first" : o === "first" ? "second" : "both")); return; }
      if (k === "I") { setCtxOpen((x) => !x); return; }
      if (k === "N") {
        setAux({ ...a, ref: c.card_ref, noteOpen: true, noteFor: null });
        setTimeout(() => noteInput.current?.focus(), 0);
        e.preventDefault();
        return;
      }
      const def = c.choices.find((x) => x.key.toUpperCase() === k);
      if (def) {
        e.preventDefault(); // a choice that opens the note field must not type its own letter into it
        kb.current.pick(def.id);
      }
    };
    const onKeyUp = (e: KeyboardEvent) => { if (e.key === " ") { e.preventDefault(); setFlip(false); } };
    const onBlur = () => setFlip(false);
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("keyup", onKeyUp);
    window.addEventListener("blur", onBlur);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("keyup", onKeyUp);
      window.removeEventListener("blur", onBlur);
    };
  }, [modal, router]);

  // ---- touch: swipe right = first choice, left = last ------------------------------------------------------------
  const swipe = useRef<{ x: number; y: number; t: number } | null>(null);
  const onPointerDown = (e: React.PointerEvent) => {
    if (e.pointerType !== "touch") return;
    swipe.current = { x: e.clientX, y: e.clientY, t: performance.now() };
  };
  const onPointerUp = (e: React.PointerEvent) => {
    const s = swipe.current;
    swipe.current = null;
    if (!s || e.pointerType !== "touch" || !card) return;
    const dx = e.clientX - s.x, dy = e.clientY - s.y;
    if (Math.abs(dx) < SWIPE_PX || Math.abs(dy) > Math.abs(dx) * 0.6 || performance.now() - s.t > 900) return;
    const list = card.choices;
    const def = dx > 0 ? list[0] : list[list.length - 1]; // a choice that needs a note opens the note sheet, never sends
    if (def) pick(def.id);
  };

  const onReason = (id: string) => {
    if (!card) return;
    setAux({ ...aux, ref: card.card_ref, reasons: aux.reasons.includes(id) ? aux.reasons.filter((x) => x !== id) : [...aux.reasons, id] });
  };

  const changeFilter = (f: QueueFilter) => setFilter(f);
  const pendingCount = r.pending.length;
  const worker = card?.labels.find((l) => l.worker)?.worker ?? null;
  const banner = card && card.card_type === "recheck_fail" && worker && (worker.status === "probation" || worker.status === "cut_off") ? worker.status : null;
  const swipeHint = card ? t("rr.swipe", { first: t(choiceKey(card, card.choices[0].id)), last: t(choiceKey(card, card.choices[card.choices.length - 1].id)) }) : "";
  const noteLabel = useMemo(() => (aux.noteFor && card ? t("rr.noteRequired", { choice: t(choiceKey(card, aux.noteFor)) }) : t("rr.noteOptional")), [aux.noteFor, card, t]);

  return (
    <div className="rr" data-tab={tab} data-testid="rapid">
      <SessionBar
        done={r.done} medianS={r.medianS} remaining={r.remaining} more={false} progress={r.progress}
        filter={filter} onFilter={changeFilter} onBulk={() => setBulk(true)} onKeys={() => setSheet(true)}
      />

      {card && (
        <>
          <div className="rr-tabs" role="tablist">
            <button type="button" role="tab" aria-selected={tab === "image"} onClick={() => setTab("image")}>{t("rr.tab.image")}</button>
            <button type="button" role="tab" aria-selected={tab === "context"} onClick={() => setTab("context")}>{t("rr.tab.context")}</button>
          </div>
          <ContextStrip card={card} open={ctxOpen || tab === "context"} onToggle={() => setCtxOpen((x) => !x)} />
        </>
      )}

      <div className="rr-main" onPointerDown={onPointerDown} onPointerUp={onPointerUp}>
        {card ? (
          <div className="rr-card" data-testid="card" data-card-ref={card.card_ref} data-card-type={card.card_type} data-audit={card.audit ? "1" : "0"}>
            <CardStage card={card} overlay={overlay} flip={flip} />
            <div className="rr-info">
              <span className="rr-type-pill" data-testid="card-type">{t(`rr.type.${card.card_type}` as never)}</span>
              <Legend card={card} overlay={overlay} flip={flip} />
              <TagsPanel card={card} />
              <ReviewerSays card={card} />
              {banner && <p className={`rr-banner ${banner}`} role="note" data-testid="status-banner">{t(banner === "cut_off" ? "rr.banner.cut_off" : "rr.banner.probation")}</p>}
              {card.audit && <p className="rr-banner audit" role="note" data-testid="audit-banner">{t("rr.audit")}</p>}
            </div>
            <div className="rr-tools" role="toolbar" aria-label={t("rr.keys")}>
              {twoSided && sides && (
                <div className="seg" role="group" aria-label={t("rr.show")}>
                  <button type="button" aria-pressed={overlay === "both"} onClick={() => setOverlay("both")} tabIndex={-1}>{t("rr.show.both")}</button>
                  <button type="button" aria-pressed={overlay === "first"} onClick={() => setOverlay("first")} tabIndex={-1}>{t("rr.show.a", { a: t(slotKey(card, sides.first!.slot)), b: "" })}</button>
                  <button type="button" aria-pressed={overlay === "second"} onClick={() => setOverlay("second")} tabIndex={-1}>{t("rr.show.b", { a: "", b: t(slotKey(card, sides.second!.slot)) })}</button>
                </div>
              )}
              <button type="button" className="btn" onClick={() => { r.skip(); }} tabIndex={-1} data-testid="skip"><kbd>S</kbd> {t("rr.skip")}</button>
              <a className="btn" href={`/disputes/${encodeURIComponent(card.dispute_refs[0])}`} tabIndex={-1}><kbd>D</kbd> {t("rr.detail")}</a>
              <button type="button" className="btn" onClick={r.undo} disabled={pendingCount === 0} tabIndex={-1} data-testid="undo"><kbd>Z</kbd> {t("rr.undo")}</button>
              <button type="button" className="btn" onClick={() => { setAux({ ...aux, ref: card.card_ref, noteOpen: true, noteFor: null }); setTimeout(() => noteInput.current?.focus(), 0); }} tabIndex={-1}><kbd>N</kbd> {t("rr.note")}</button>
            </div>
          </div>
        ) : r.error ? (
          <div className="rr-empty"><ErrorBox error={r.error} onRetry={r.reload} /></div>
        ) : r.empty ? (
          <div className="rr-empty" data-testid="queue-empty">
            <h2>{t("rr.empty")}</h2>
            <p className="muted">{t("rr.emptyHint")}</p>
            <button type="button" className="btn primary" onClick={r.reload}>{t("rr.reload")}</button>
          </div>
        ) : (
          <div className="rr-empty" role="status" aria-busy="true"><div className="rr-skeleton" /><p className="muted">{t("rr.loading")}</p></div>
        )}
        <Toasts latest={r.latest} count={pendingCount} onUndo={r.undo} toasts={r.toasts} onDismiss={r.dismissToast} />
      </div>

      {r.runEnd && (
        <div className="rr-run" role="status" data-testid="run-end">
          <span>{t("rr.runEnd", { n: r.runEnd.count })} <b>{r.runEnd.name}</b></span>
          {probDone ? <b role="status" data-testid="probation-done">{t("rr.probationDone")}</b>
            : <button type="button" className="btn" onClick={() => setProbFor(r.runEnd!.labelerId)} data-testid="probation">{t("rr.probation")}</button>}
          <button type="button" className="link-btn" onClick={r.dismissRunEnd}>×</button>
        </div>
      )}
      {probFor && <WorkerActionDialog workerId={probFor} action="probation" onClose={() => setProbFor(null)} onDone={() => { setProbFor(null); setProbDone(true); }} />}
      {r.nudge && (
        <div className="rr-run nudge" role="status" data-testid="nudge">
          <span>{t("rr.nudge")}</span>
          <button type="button" className="btn" onClick={r.dismissNudge} tabIndex={-1}>{t("rr.nudgeOk")}</button>
        </div>
      )}

      {card && aux.noteOpen && (
        <form
          className="rr-notepanel" data-testid="note-panel"
          onSubmit={(e) => {
            e.preventDefault();
            if (aux.noteFor) pick(aux.noteFor);
            else setAux({ ...aux, noteOpen: false });
          }}
        >
          <label htmlFor="rr-note">{noteLabel}</label>
          <input
            id="rr-note" ref={noteInput} autoFocus value={aux.note} placeholder={t("rr.notePlaceholder")} maxLength={4000} autoComplete="off"
            aria-required={!!aux.noteFor}
            onChange={(e) => setAux({ ...aux, ref: card.card_ref, note: e.target.value })}
            onKeyDown={(e) => { if (e.key === "Escape") { e.preventDefault(); setAux({ ...aux, noteOpen: false, noteFor: null }); (e.target as HTMLElement).blur(); } }}
            data-testid="note-input"
          />
          <button type="submit" className="btn primary">{aux.noteFor ? t(choiceKey(card, aux.noteFor)) : t("rr.send")}</button>
          <button type="button" className="btn" onClick={() => setAux({ ...aux, noteOpen: false, noteFor: null })}>{t("rr.cancel")}</button>
        </form>
      )}

      {card && (
        <>
          <p className="rr-swipehint">{swipeHint}</p>
          <ChoiceBar card={card} reasons={aux.reasons} onReason={onReason} onPick={(id) => pick(id)} noteFor={aux.noteFor} />
        </>
      )}
      {sheet && <ShortcutSheet onClose={() => setSheet(false)} />}
      {bulk && <BulkDialog onClose={() => setBulk(false)} onResolved={r.reload} initialLabeler={filter.labeler_id} initialClassPair={filter.class_pair} />}
    </div>
  );
}
