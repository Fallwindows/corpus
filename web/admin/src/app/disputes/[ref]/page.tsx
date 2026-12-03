"use client";
// The dispute detail page: for the hard cases Rapid Resolve hands over (D key). The same card, the same choices,
// the same one-card transaction (a pair is decided as a pair), with more room to read.
import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CardStage, Legend, type Overlay } from "@/components/rapid/CardStage";
import { ReviewerSays } from "@/components/rapid/ContextStrip";
import { TagsPanel } from "@/components/rapid/TagsPanel";
import { choiceHelpKey, choiceKey, classLabel, disputedParagraph, ordinal, plainMd, slotKey } from "@/components/rapid/names";
import { ErrorBox, KindBadge, Loading, PageHead, StatusBadge } from "@/components/bits";
import { api, ApiError } from "@/lib/api";
import { useDisputes } from "@/lib/hooks";
import { useI18n } from "@/lib/i18n";
import type { ChoiceId } from "@/lib/rapid/decisions";
import { sendWithRetry, type SendOutcome } from "@/lib/rapid/send";
import { suggestionFields } from "@/lib/rapid/suggestion";
import type { DecisionResolveResult, DisputeDetail as Detail } from "@/lib/rapid/types";
import { sidesOf } from "@/lib/rapid/view";
import { MAX_ATTEMPTS, newKey } from "@/lib/resolve";
import { useLoad } from "@/lib/useLoad";
import { formatAge } from "@/lib/util";

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

type Phase =
  | { p: "idle" }
  | { p: "confirm"; choice: ChoiceId }
  | { p: "sending"; retry?: { n: number; ms: number } }
  | { p: "done"; outcome: SendOutcome<DecisionResolveResult> };

export default function DisputeDetail() {
  const { t, lang } = useI18n();
  const router = useRouter();
  const params = useParams<{ ref: string }>();
  const ref = decodeURIComponent(params.ref);
  const fn = useCallback((s: AbortSignal) => api.disputeDetail(ref, s), [ref]);
  const { data, error, loading, reload } = useLoad<Detail>(fn);
  const list = useDisputes();
  const [overlay, setOverlay] = useState<Overlay>("both");
  const [flip, setFlip] = useState(false);
  const [note, setNote] = useState("");
  const [reasons] = useState<string[]>([]);
  const [phase, setPhase] = useState<Phase>({ p: "idle" });
  // One Idempotency-Key per confirmed click, kept for "Try again" so a retry is the very same request.
  const action = useRef<{ choice: ChoiceId; note: string | null; key: string; shownAt: number } | null>(null);
  const shownAt = useRef(0);
  useEffect(() => { shownAt.current = performance.now(); setPhase({ p: "idle" }); setNote(""); setOverlay("both"); }, [ref]);

  const card = data?.card;
  const dispute = data?.dispute;

  // J / K: previous / next open dispute (the other half of a pair is skipped: it is the same card)
  const { prev, nextRef } = useMemo(() => {
    const rows = list.data ?? [];
    const i = rows.findIndex((d) => d.dispute_ref === ref);
    if (i < 0) return { prev: null, nextRef: null };
    const cr = rows[i].card_ref;
    let p: string | null = null, n: string | null = null;
    for (let j = i - 1; j >= 0; j--) if (!cr || rows[j].card_ref !== cr) { p = rows[j].dispute_ref; break; }
    for (let j = i + 1; j < rows.length; j++) if (!cr || rows[j].card_ref !== cr) { n = rows[j].dispute_ref; break; }
    return { prev: p, nextRef: n };
  }, [list.data, ref]);
  const go = useCallback((r: string | null) => { if (r) router.push(`/disputes/${encodeURIComponent(r)}`); }, [router]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
      if ((e.target as HTMLElement | null)?.closest("input,textarea,select,[contenteditable]")) return;
      const k = e.key.toLowerCase();
      if (k === "j") go(prev);
      else if (k === "k") go(nextRef);
      else if (k === " " && card && sidesOf(card).second && !(e.target as HTMLElement | null)?.closest("button,a")) { e.preventDefault(); setFlip(true); }
      else if (k === "o" && card && sidesOf(card).second) setOverlay((o) => (o === "both" ? "first" : o === "first" ? "second" : "both"));
    };
    const up = (e: KeyboardEvent) => { if (e.key === " ") setFlip(false); };
    window.addEventListener("keydown", onKey);
    window.addEventListener("keyup", up);
    return () => { window.removeEventListener("keydown", onKey); window.removeEventListener("keyup", up); };
  }, [go, prev, nextRef, card]);

  async function send() {
    const a = action.current;
    if (!a || !card) return;
    setPhase({ p: "sending" });
    const sug = suggestionFields(card, a.choice);
    const out = await sendWithRetry(
      () => api.resolveCard(card.card_ref, {
        choice: a.choice, reasons, note: a.note, decision_ms: Math.round(performance.now() - a.shownAt), mode: "detail",
        suggestion_shown: sug.shown, suggestion_accepted: sug.accepted,
      }, a.key),
      sleep,
      (n, ms) => setPhase({ p: "sending", retry: { n, ms } }),
    );
    setPhase({ p: "done", outcome: out });
    if (out.kind === "ok" || out.kind === "already_resolved") { reload(); list.reload(); }
  }
  function confirm(choice: ChoiceId) {
    action.current = { choice, note: note.trim() || null, key: newKey(), shownAt: shownAt.current };
    void send();
  }

  const sides = card ? sidesOf(card) : null;
  const twoSided = !!sides?.second;
  const open = card?.state === "open";
  const outcome = phase.p === "done" ? phase.outcome : undefined;
  const resolved = outcome?.kind === "ok" || outcome?.kind === "already_resolved";
  const busy = phase.p === "sending";
  const confirmDef = phase.p === "confirm" ? card?.choices.find((c) => c.id === phase.choice) : undefined;
  const needsNote = !!confirmDef?.requires_note && !note.trim();
  const compareLabel = !card ? "" : card.card_type === "disagreement" ? t("dd.mode.ab") : card.card_type === "major_fix" ? t("dd.mode.orig") : card.card_type === "gold_fail" ? t("dd.mode.gold") : t("dd.mode.label");

  return (
    <>
      <p className="back"><Link href="/disputes">← {t("detail.backToQueue")}</Link></p>
      <PageHead title={t("detail.title")}>
        <span className="mono">{ref}</span>
        <span className="dd-nav" role="group" aria-label="J / K">
          <button type="button" className="btn" disabled={!prev} onClick={() => go(prev)} data-testid="prev">{t("dd.prev")}</button>
          <button type="button" className="btn" disabled={!nextRef} onClick={() => go(nextRef)} data-testid="next">{t("dd.next")}</button>
        </span>
      </PageHead>

      {error && (error.status === 404
        ? <div className="callout warn" role="note">{t("detail.notFound")}</div>
        : <ErrorBox error={error as ApiError} onRetry={reload} />)}
      {loading && !data && <Loading />}

      {card && dispute && (
        <div className="dd-grid">
          <section className="dd-stage card" aria-label={t("detail.asset")}>
            <div className="dd-stagebox" data-testid="detail-stage">
              <CardStage card={card} overlay={overlay} flip={flip} />
              <div className="rr-info">
                <Legend card={card} overlay={overlay} flip={flip} />
                <TagsPanel card={card} />
              </div>
            </div>
            <div className="row">
              <b>{t("dd.compare")}:</b> <span data-testid="compare-mode">{compareLabel}</span>
              {twoSided && sides && (
                <div className="seg" role="group" aria-label={t("rr.show")} data-testid="overlay-toggle">
                  <button type="button" aria-pressed={overlay === "both"} onClick={() => setOverlay("both")}>{t("rr.show.both")}</button>
                  <button type="button" aria-pressed={overlay === "first"} onClick={() => setOverlay("first")}>{t("rr.show.a", { a: t(slotKey(card, sides.first!.slot)), b: "" })}</button>
                  <button type="button" aria-pressed={overlay === "second"} onClick={() => setOverlay("second")}>{t("rr.show.b", { a: "", b: t(slotKey(card, sides.second!.slot)) })}</button>
                </div>
              )}
              <span className="muted small">{t("rr.holdSpace")} · O · F</span>
            </div>
          </section>

          <div className="dd-side">
            <dl className="facts dd-facts">
              <div><dt>{t("col.kind")}</dt><dd><KindBadge kind={dispute.kind} /> <span className="muted small">{t(`rr.type.${card.card_type}` as never)}</span></dd></div>
              <div><dt>{t("col.age")}</dt><dd>{formatAge(dispute.created_at)}</dd></div>
              <div><dt>{t("detail.state")}</dt><dd>{dispute.state}</dd></div>
              <div data-testid="agreement"><dt>{t("dd.agreement")}</dt><dd>{card.score !== null ? <>{card.score.toFixed(2)}{card.comparison?.detail.threshold != null && <span className="muted small"> / {card.comparison.detail.threshold.toFixed(2)}</span>}</> : "—"}</dd></div>
              <div><dt>{t("detail.task")}</dt><dd className="mono">{dispute.task_ref}</dd></div>
              <div><dt>{t("detail.assetId")}</dt><dd className="mono">{dispute.asset_id}</dd></div>
            </dl>

            {card.review?.reason && (
              <section className="card" aria-labelledby="h-reason">
                <h2 id="h-reason">{t("dd.reviewerReason")}</h2>
                <ReviewerSays card={card} />
                {card.review.reviewer && card.review.reviewer.upheld_rate !== null && (
                  <p className="muted small">{card.review.reviewer.display_name}: {t("rr.ctx.reviewer", { p: Math.round(card.review.reviewer.upheld_rate * 100), n: card.review.reviewer.calls })}</p>
                )}
              </section>
            )}

            <section className="card" aria-labelledby="h-lab">
              <h2 id="h-lab">{t("dd.labeler")}</h2>
              {card.labels.filter((l) => l.worker).map((l) => {
                const w = l.worker!;
                return (
                  <p key={l.slot} data-testid="labeler-card">
                    <b>{t(slotKey(card, l.slot))}:</b>{" "}
                    <Link href={`/workers/${w.worker_id}`}>{w.display_name}</Link> <StatusBadge status={w.status} />
                    <br />
                    <span className="muted small">
                      {w.agreement_rate !== null ? t("rr.ctx.agreement", { p: Math.round(w.agreement_rate * 100) }) : "—"} · {t("rr.ctx.openDisputes", { n: w.open_disputes })}
                      {w.fails_this_week > 0 && <> · <b className="flag">{t("rr.ctx.failsWeek", { ord: ordinal(w.fails_this_week, lang) })}</b></>}
                    </span>
                  </p>
                );
              })}
              <p className="muted small">{classListText(card, lang)}</p>
              <p className="rr-instr small">{plainMd(disputedParagraph(card, lang))}</p>
            </section>

            {!open && card.resolution && (
              <section className="card" aria-labelledby="h-done" data-testid="resolution">
                <h2 id="h-done">{t("dd.resolvedBy")}</h2>
                <dl className="facts dd-facts">
                  <div><dt>{t("dd.choice")}</dt><dd>{card.resolution.choice ? t(choiceKey(card, card.resolution.choice as ChoiceId)) : "—"}</dd></div>
                  <div><dt>{t("disputes.resolvedAt")}</dt><dd>{card.resolution.resolved_at ? new Date(card.resolution.resolved_at).toLocaleString() : "—"}</dd></div>
                  <div><dt>mode</dt><dd>{card.resolution.mode ?? "—"}</dd></div>
                </dl>
                {card.resolution.note && <p>“{card.resolution.note}”</p>}
              </section>
            )}

            {open && !resolved && (
              <section aria-labelledby="h-decision" className="card" data-testid="decision">
                <h2 id="h-decision">{t("detail.decision")}</h2>
                {card.dispute_refs.length > 1 && <p className="muted small">{t("dd.sameCard")}</p>}
                <label htmlFor="note">{t("detail.note")}</label>
                <textarea id="note" rows={3} maxLength={4000} value={note} disabled={busy} onChange={(e) => setNote(e.target.value)} />
                {phase.p === "idle" && (
                  <div className="dd-choices">
                    {card.choices.map((c) => (
                      <button key={c.id} type="button" className="btn" data-testid={`detail-${c.id}`} onClick={() => setPhase({ p: "confirm", choice: c.id })}>
                        <kbd>{c.key}</kbd> {t(choiceKey(card, c.id))}
                      </button>
                    ))}
                  </div>
                )}
                {phase.p === "confirm" && confirmDef && (
                  <div className="confirm" role="group" aria-label={t("detail.decision")}>
                    <p>{t(choiceHelpKey(confirmDef.id))}</p>
                    {needsNote && <p className="err-text" role="alert">{t("rr.noteRequired", { choice: t(choiceKey(card, confirmDef.id)) })}</p>}
                    <div className="row">
                      <button type="button" autoFocus className="btn primary" disabled={needsNote} onClick={() => confirm(confirmDef.id)} data-testid="confirm">
                        {t("detail.confirm", { what: t(choiceKey(card, confirmDef.id)) })}
                      </button>
                      <button type="button" className="btn" onClick={() => setPhase({ p: "idle" })}>{t("detail.cancel")}</button>
                    </div>
                  </div>
                )}
                {phase.p === "sending" && (
                  <p role="status" className="muted">
                    {phase.retry ? t("detail.retrying", { n: phase.retry.n + 1, max: MAX_ATTEMPTS, s: Math.ceil(phase.retry.ms / 1000) }) : t("detail.sending")}
                  </p>
                )}
                {outcome?.kind === "unavailable" && (
                  <div role="alert" className="callout err">
                    <div>{t("detail.unavailable")}</div>
                    <div className="row"><button type="button" className="btn" onClick={() => void send()}>{t("detail.tryAgain")}</button></div>
                  </div>
                )}
                {outcome?.kind === "conflict" && <div role="alert" className="callout err">{t("detail.conflict")}</div>}
                {outcome?.kind === "forbidden" && <div role="status" className="callout warn">{t("rr.toast.own")}</div>}
                {outcome?.kind === "error" && <div role="alert" className="callout err">{outcome.message} <code>{outcome.status} {outcome.code}</code></div>}
              </section>
            )}

            {outcome?.kind === "ok" && (
              <div role="status" className="callout ok" data-testid="resolved">
                {t(outcome.replayed ? "detail.resolvedReplay" : "detail.resolved", { state: outcome.result.results.map((r) => r.task_state).join(" + ") || "—" })}{" "}
                {nextRef ? <Link href={`/disputes/${encodeURIComponent(nextRef)}`}>{t("dd.next")}</Link> : <Link href="/disputes">{t("detail.backToQueue")}</Link>}
              </div>
            )}
            {outcome?.kind === "already_resolved" && (
              <div role="status" className="callout warn">{t("rr.toast.already")} <Link href="/disputes">{t("detail.backToQueue")}</Link></div>
            )}
          </div>
        </div>
      )}
    </>
  );
}

function classListText(card: Detail["card"], lang: "en" | "es"): string {
  return card.project.classes.map((c) => classLabel(card.project.classes, c.id, lang)).join(" · ");
}
