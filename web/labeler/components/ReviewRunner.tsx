"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, LEASE_LOST_CODES, paths, previewFix, type HeldLease, type SkipReason } from "@/lib/api";
import { briefOf, classesOf } from "@/lib/classes";
import type { MsgKey } from "@/lib/i18n";
import type { Outcome } from "@/lib/outbox";
import { Previewer, type Badge } from "@/lib/previewer";
import { CHIP_KEY, NOTE_MAX, packReason, REJECT_CHIPS } from "@/lib/reasons";
import { loadHeld, saveHeld } from "@/lib/storage";
import { findTaskUI } from "@/tasks/registry";
import { useClasses } from "@/tasks/shared/useClasses";
import type { TaskCtx } from "@/tasks/types";
import { useApp } from "./AppProvider";
import { Chips, chipStyles } from "./Chips";
import { LeaseTimer } from "./Chrome";
import { DockProvider } from "./Dock";
import { firstTimeFor, hasInstructions, InstructionsDrawer } from "./Instructions";
import type { MediaStatus } from "./MediaView";
import { Sheet } from "./Sheet";
import { SkipSheet } from "./SkipSheet";
import { TaskSkeleton } from "./Skeleton";
import { SubmitResult, type Result } from "./SubmitResult";
import { useLeasePrefetch } from "./useLeasePrefetch";
import r from "./ReviewRunner.module.css";
import s from "./TaskRunner.module.css";

type Phase =
  | { p: "loading" }
  | { p: "task" }
  | { p: "expired" }
  | { p: "empty" }
  | { p: "error"; msg: MsgKey; code?: string };

const CLAIM_RETRIES = 3;
/** Current task plus this many prefetched (the cap is 3 leases per worker, behavior.md). */
export const REVIEW_AHEAD = 2;

function errKey(e: ApiError): MsgKey {
  if (e.status === 0) return "networkError";
  if (e.status === 403) return "notAllowed";
  if (e.status === 429) return "tooManyLeases";
  if (e.status >= 500) return "serverBusy";
  return "genericError";
}

const sameJson = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
const isTyping = (el: EventTarget | null) => el instanceof HTMLElement && /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName);

function assetOf(l: HeldLease) {
  const top = (l as HeldLease & { work_url?: string | null }).work_url;
  return l.asset.work_url || !top ? l.asset : { ...l.asset, work_url: top };
}

/**
 * Reviewer, one card at a time (ui-stage "Reviewer additions"): Approve is the default (Enter), Fix
 * opens the same editor pre-filled, Reject needs a reason chip. The next tasks are claimed and their
 * pictures loaded while this one is on screen. The labeler is never shown.
 */
export function ReviewRunner() {
  const { t, workerId, projectId, outbox } = useApp();
  const router = useRouter();
  const { take, topUp } = useLeasePrefetch("reviewer", REVIEW_AHEAD);
  const [phase, setPhase] = useState<Phase>({ p: "loading" });
  const [lease, setLease] = useState<HeldLease | null>(null);
  const [mode, setMode] = useState<"view" | "fix">("view");
  const [draft, setDraft] = useState<unknown>(null);
  const [badge, setBadge] = useState<Badge>({ state: "idle" });
  const [busy, setBusy] = useState(false);
  const [busyMsg, setBusyMsg] = useState<MsgKey | null>(null);
  const [media, setMedia] = useState<MediaStatus>("loading");
  const [result, setResult] = useState<Result | null>(null);
  const [hint, setHint] = useState<MsgKey | null>(null);
  const [leaseWarn, setLeaseWarn] = useState(false);
  const [dockEl, setDockEl] = useState<HTMLDivElement | null>(null);
  const [instrOpen, setInstrOpen] = useState(false);
  const [skipOpen, setSkipOpen] = useState(false);
  const [rejectOpen, setRejectOpen] = useState(false);
  const [chip, setChip] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [correctCls, setCorrectCls] = useState<string | null>(null);
  const [rejectErr, setRejectErr] = useState<MsgKey | null>(null);
  const claiming = useRef(false);

  const ui = useMemo(() => (lease ? findTaskUI(lease.schema_id, lease.schema_version) : null), [lease]);
  const project = useMemo(() => briefOf(lease), [lease]);
  const ctx: TaskCtx | null = useMemo(
    () => (lease ? { asset: assetOf(lease), project, schemaVersion: lease.schema_version } : null), [lease, project]);
  const cset = useClasses(project);
  const canReview = !!(ui && lease && ui.mediaTypes.includes(lease.asset.media_type));
  const fixAllowed = project.fix_allowed;

  /** The label as the editor would send it unchanged: a fix equal to this is "no change yet". */
  const original = useMemo(() => {
    if (!ui || !ctx || !lease) return null;
    const d = ui.fromPayload(lease.label_under_review, ctx);
    return d === null ? null : ui.toPayload(d as never, ctx);
  }, [ui, ctx, lease]);

  const hold = useCallback((l: HeldLease | null, d: unknown) => {
    if (workerId) saveHeld(workerId, "reviewer", l ? { lease: l, draft: d } : null);
  }, [workerId]);

  const resetCard = useCallback(() => {
    setMode("view"); setDraft(null); setBadge({ state: "idle" }); setHint(null);
    setChip(null); setNote(""); setCorrectCls(null); setRejectErr(null); setRejectOpen(false); setSkipOpen(false);
  }, []);

  const next = useCallback(async () => {
    if (!workerId || claiming.current) return;
    claiming.current = true;
    setPhase({ p: "loading" });
    setLease(null);
    resetCard();
    try {
      for (let i = 0; ; i++) {
        try {
          const l = await take();
          if (!l) { hold(null, null); setPhase({ p: "empty" }); return; }
          setLease(l); setDraft(null); hold(l, null);
          setPhase({ p: "task" });
          return;
        } catch (e) {
          const err = e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e));
          if (err.status >= 500 && i < CLAIM_RETRIES) {
            await new Promise((res) => setTimeout(res, Math.max(err.retryAfterMs ?? 0, 500 * 2 ** i)));
            continue;
          }
          setPhase({ p: "error", msg: errKey(err), code: err.code });
          return;
        }
      }
    } finally {
      claiming.current = false;
    }
  }, [workerId, take, hold, resetCard]);

  // A new screen starts at the top (the home screen above it is longer than a phone).
  useEffect(() => { window.scrollTo(0, 0); }, []);

  // Resume the open card after a reload (a draft means we were fixing it), else take the next one.
  useEffect(() => {
    if (!workerId) { router.replace("/signin"); return; }
    const h = loadHeld(workerId, "reviewer");
    if (h && h.lease.project_id === projectId && Date.parse(h.lease.expires_at) - (Date.now() + h.lease.clock_offset_ms) > 5_000) {
      setLease(h.lease);
      if (h.draft != null) { setDraft(h.draft); setMode("fix"); }
      setPhase({ p: "task" });
      void topUp();
    } else {
      void next();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workerId]);

  useEffect(() => {
    if (!lease || !workerId) return;
    if (firstTimeFor(workerId, lease.project_id, project)) setInstrOpen(true);
  }, [lease, workerId, project]);

  useEffect(() => {
    if (!result || result.state === "rejected") return;
    const id = setTimeout(() => setResult(null), 6_000);
    return () => clearTimeout(id);
  }, [result]);

  // ---- the live minor/major badge: the server scores, we only ask (debounced, in order) ----
  const previewer = useMemo(() => (lease && workerId
    ? new Previewer((p) => previewFix(workerId, lease.task_ref, lease.lease_token, p), setBadge)
    : null), [lease, workerId]);
  useEffect(() => () => previewer?.dispose(), [previewer]);
  useEffect(() => {
    if (mode !== "fix" || !previewer || !ui || !ctx) return;
    if (ui.blockKey?.(draft as never, ctx)) { previewer.idle(); return; }
    const payload = ui.toPayload(draft as never, ctx);
    if (original && sameJson(payload, original)) previewer.idle(); else previewer.request(payload);
  }, [mode, draft, previewer, ui, ctx, original]);

  const onDraft = useCallback((d: unknown) => {
    setDraft(d); setHint(null);
    if (lease) hold(lease, d);
  }, [lease, hold]);

  const startFix = useCallback(() => {
    if (!ui || !ctx || !lease || !fixAllowed || !canReview) return;
    const d = ui.fromPayload(lease.label_under_review, ctx) ?? ui.emptyDraft(ctx);
    setDraft(d); setMode("fix"); setBadge({ state: "idle" }); hold(lease, d);
  }, [ui, ctx, lease, fixAllowed, canReview, hold]);

  const backToView = useCallback(() => {
    setMode("view"); setDraft(null); setBadge({ state: "idle" }); setHint(null);
    if (lease) hold(lease, null);
  }, [lease, hold]);

  const onExpire = useCallback(() => { hold(null, null); setPhase({ p: "expired" }); }, [hold]);

  const finish = useCallback(async (o: Outcome) => {
    if (o.type === "done") {
      setResult(o.late ? { state: "late" } : { state: "sent", replayed: o.replayed });
      hold(null, null);
      await next();
    } else if (o.type === "queued") {
      setResult({ state: "saved" });
      hold(null, null);
      await next();
    } else if ((o.status === 409 && LEASE_LOST_CODES.has(o.code)) || o.status === 404) {
      hold(null, null);
      await next();
      setResult({ state: "rejected", why: "whyLeaseLost", detail: o.code });
    } else if (o.status === 403) {
      hold(null, null);
      setPhase({ p: "error", msg: "notAllowed", code: o.code });
    } else {
      setResult({ state: "rejected", why: o.code === "INVALID_PAYLOAD" ? "whyInvalid" : "whyRefused", detail: `${o.code}: ${o.message}` });
    }
  }, [hold, next]);

  const decide = useCallback(async (decision: "approve" | "reject" | "fix", extra: { reason?: string; corrected?: Record<string, unknown> } = {}) => {
    if (!lease || !workerId || busy || phase.p !== "task") return;
    setBusy(true); setBusyMsg("submitting"); setResult(null);
    try {
      const entry = outbox.create({
        workerId, kind: "decide", taskRef: lease.task_ref, path: paths.decide(lease.task_ref),
        body: {
          lease_token: lease.lease_token, decision, reason: extra.reason ?? null,
          ...(extra.corrected ? { corrected_payload: extra.corrected } : {}),
        },
      });
      await finish(await outbox.send(entry, { onRetry: () => setBusyMsg("serverBusy") }));
    } finally {
      setBusy(false); setBusyMsg(null);
    }
  }, [lease, workerId, busy, phase.p, outbox, finish]);

  const mediaReady = media === "ok" || media === "placeholder";
  const approve = useCallback(() => { if (mediaReady) void decide("approve"); }, [decide, mediaReady]);

  const sendFix = useCallback(() => {
    if (!ui || !ctx || busy) return;
    const bk = ui.blockKey?.(draft as never, ctx);
    if (bk) { setHint(bk); return; }
    const payload = ui.toPayload(draft as never, ctx);
    if (original && sameJson(payload, original)) { setHint("fixNoChange"); return; }
    void decide("fix", { corrected: payload });
  }, [ui, ctx, busy, draft, original, decide]);

  const openReject = useCallback(() => {
    setRejectErr(null); setRejectOpen(true);
  }, []);

  /** Classes a single-choice reject may name: every class but the label's own (the server refuses that one with 422). */
  const ownCls = useMemo(() => {
    const p = lease?.label_under_review as { cls?: unknown; tags?: unknown } | null;
    return typeof p?.cls === "string" ? p.cls : Array.isArray(p?.tags) && typeof p.tags[0] === "string" ? (p.tags[0] as string) : null;
  }, [lease]);
  const needClass = !fixAllowed && project.classes.length > 0;
  const classChoices = useMemo(() => classesOf(project).filter((c) => c.id !== ownCls), [project, ownCls]);

  const confirmReject = useCallback(() => {
    if (!chip) { setRejectErr("rejectNeedChip"); return; }
    if (needClass && !correctCls) { setRejectErr("rejectNeedClass"); return; }
    let corrected: Record<string, unknown> | undefined;
    if (needClass && correctCls && ui && ctx) corrected = ui.toPayload({ tags: [correctCls] } as never, ctx);
    setRejectOpen(false);
    void decide("reject", { reason: packReason(chip, note), corrected });
  }, [chip, note, needClass, correctCls, ui, ctx, decide]);

  const skip = useCallback(async (reason: SkipReason) => {
    if (!lease || !workerId || busy) return;
    setSkipOpen(false); setBusy(true); setResult(null);
    try {
      if (phase.p === "task") {
        const entry = outbox.create({
          workerId, kind: "release", taskRef: lease.task_ref, path: paths.release(lease.task_ref),
          body: { lease_token: lease.lease_token, skip: true, reason },
        });
        await outbox.send(entry);
      }
      hold(null, null);
      await next();
    } finally {
      setBusy(false);
    }
  }, [lease, workerId, busy, phase.p, outbox, hold, next]);

  // Keyboard: Enter approves (never also pressing a focused button), F fixes, R rejects, I opens the instructions.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.repeat || e.ctrlKey || e.metaKey || e.altKey || isTyping(e.target)) return;
      if (document.querySelector("[data-sheet-open]")) return;
      if (phase.p !== "task" || busy || !canReview) return;
      if (mode === "view") {
        if (e.key === "Enter") { e.preventDefault(); approve(); }
        else if (e.key === "f" || e.key === "F") { if (fixAllowed) { e.preventDefault(); startFix(); } }
        else if (e.key === "r" || e.key === "R") { e.preventDefault(); openReject(); }
        else if (e.key === "i" || e.key === "I") { e.preventDefault(); setInstrOpen(true); }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [phase.p, busy, canReview, mode, fixAllowed, approve, startFix, openReject]);

  if (!workerId) return null;

  const shell = (children: React.ReactNode) => (
    <div className={`stack ${s.wrap}`}>
      {result && <SubmitResult result={result} onDismiss={() => setResult(null)} />}
      {children}
    </div>
  );
  if (phase.p === "loading") return shell(<TaskSkeleton />);
  if (phase.p === "empty") {
    return shell(
      <div className={`card stack ${s.center}`} data-testid="empty">
        <svg width="64" height="64" viewBox="0 0 64 64" aria-hidden="true"><circle cx="32" cy="32" r="32" fill="var(--tint)" /><path d="M20 33l8 8 16-18" stroke="var(--blue)" strokeWidth="4" fill="none" strokeLinecap="round" strokeLinejoin="round" /></svg>
        <h1 className={s.stateTitle}>{t("noReviewsTitle")}</h1>
        <p className="muted">{t("noReviewsBody")}</p>
        <div className={s.actions}>
          <button type="button" className="btn" onClick={() => void next()}>{t("checkAgain")}</button>
          <Link href="/calls" className="btn btn-ghost">{t("yourCalls")}</Link>
          <Link href="/home" className="btn btn-ghost">{t("back")}</Link>
        </div>
      </div>);
  }
  if (phase.p === "error") {
    return shell(
      <div className={`card stack ${s.center}`} role="alert" data-testid="error">
        <svg width="64" height="64" viewBox="0 0 64 64" aria-hidden="true"><circle cx="32" cy="32" r="32" fill="var(--danger-tint)" /><path d="M32 19v17" stroke="var(--danger)" strokeWidth="4" strokeLinecap="round" /><circle cx="32" cy="45" r="2.6" fill="var(--danger)" /></svg>
        <h1 className={s.stateTitle}>{t(phase.msg)}</h1>
        {phase.code && <p className="small muted mono">{t("errorCode")}: {phase.code}</p>}
        <div className={s.actions}>
          {phase.msg !== "notAllowed" && <button type="button" className="btn" onClick={() => void next()}>{t("tryAgain")}</button>}
          <Link href="/home" className="btn btn-ghost">{t("back")}</Link>
        </div>
      </div>);
  }
  if (!lease || !ctx) return null;

  const expired = phase.p === "expired";
  const fixing = mode === "fix";
  const showInstr = hasInstructions(project) || project.classes.length > 0;

  return (
    <div className={`stack ${s.wrap} ${s.task}`} data-testid="review-task" data-mode={mode} data-schema={`${lease.schema_id}@${lease.schema_version}`}>
      <div className={`row spread ${s.head}`}>
        <div className={s.titleBox}>
          <h1 className={s.title}>{fixing ? t("fixTitle") : t("reviewTitle")}</h1>
          {project.name && <span className={s.project}>{project.name}</span>}
        </div>
        <div className={r.headRight}>
          {!expired && !fixing && (
            <button type="button" className={`btn btn-ghost ${r.skipLink}`} onClick={() => setSkipOpen(true)} disabled={busy} data-testid="skip">{t("skip")}</button>
          )}
          {!expired && <LeaseTimer expiresAt={lease.expires_at} offsetMs={lease.clock_offset_ms} onExpire={onExpire} onWarn={setLeaseWarn} />}
        </div>
      </div>
      {!expired && leaseWarn && <div className="banner banner-warn" role="alert" data-testid="lease-warning">{t("leaseWarning")}</div>}
      {expired && (
        <div className={`banner banner-error ${s.expired}`} role="alert" data-testid="expired">
          <span>{t("leaseExpired")}</span>
          <button type="button" className="btn" onClick={() => void next()} data-testid="skip">{t("next")}</button>
        </div>
      )}
      <p className={`muted ${s.help}`}>{fixing ? t("fixHelp") : fixAllowed ? t("reviewHelp") : t("reviewHelpOne")}</p>

      <DockProvider el={dockEl}>
        <div className={s.body}>
          <div className={s.workspace}>
            {!ui ? (
              <p className="banner banner-warn">{t("unsupportedTask", { schema: `${lease.schema_id}@${lease.schema_version}` })}</p>
            ) : !canReview ? (
              <p className="banner banner-info" data-testid="video-note">{t("videoNote")}</p>
            ) : fixing ? (
              <ui.Editor key={`${lease.task_ref}-fix`} {...ctx} workerId={workerId} draft={draft as never} onChange={onDraft}
                onMediaStatus={setMedia} onSubmitShortcut={sendFix} disabled={busy} mode="fix" />
            ) : (
              <ui.Viewer key={lease.task_ref} {...ctx} workerId={workerId} payload={lease.label_under_review} onMediaStatus={setMedia} />
            )}
            <p className={s.protected}>
              <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="7" width="10" height="7" rx="1.5" /><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" /></svg>
              {t("mediaProtected")}
            </p>
          </div>

          <div className={s.dock} data-testid="dock">
            <div ref={setDockEl} className={s.dockTools} />
            {fixing && <FixBadge badge={badge} unchanged={!!original && !!ui && !!ctx && sameJson(ui.toPayload(draft as never, ctx), original)} />}
            {hint && <p className={s.hint} role="alert" data-testid="submit-hint">{t(hint)}</p>}
            {result && <SubmitResult result={result} onDismiss={() => setResult(null)} />}
            {!expired && ui && canReview && (
              <div className={s.actionbar}>
                {showInstr && (
                  <button type="button" className={`btn btn-ghost ${s.iconBtn}`} onClick={() => setInstrOpen(true)}
                    aria-label={t("instructions")} title={t("instructions")} data-testid="open-instructions">
                    <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5z" /><path d="M4 20.5A2.5 2.5 0 0 0 6.5 23H20v-5" /></svg>
                  </button>
                )}
                {fixing ? (
                  <>
                    <button type="button" className="btn btn-ghost" onClick={backToView} disabled={busy} data-testid="fix-back">{t("fixBack")}</button>
                    <button type="button" className={`btn ${s.primary}`} onClick={sendFix} disabled={busy || !mediaReady} data-testid="send-fix">
                      {busy && busyMsg ? t(busyMsg) : t("sendFix")}
                    </button>
                  </>
                ) : (
                  <>
                    <button type="button" className="btn btn-outline-danger" onClick={openReject} disabled={busy || !mediaReady} data-testid="reject">{t("reject")}</button>
                    {fixAllowed && (
                      <button type="button" className="btn btn-ghost" onClick={startFix} disabled={busy || !mediaReady} data-testid="fix">{t("fix")}</button>
                    )}
                    <button type="button" className={`btn ${r.approve}`} onClick={approve} disabled={busy || !mediaReady} data-testid="approve">
                      {busy && busyMsg ? t(busyMsg) : t("approve")}<kbd className={r.k} aria-hidden="true">Enter</kbd>
                    </button>
                  </>
                )}
              </div>
            )}
          </div>
        </div>
      </DockProvider>

      <InstructionsDrawer open={instrOpen} onClose={() => setInstrOpen(false)} project={project} />
      <SkipSheet open={skipOpen} onClose={() => setSkipOpen(false)} onPick={(x) => void skip(x)} />
      <Sheet open={rejectOpen} onClose={() => setRejectOpen(false)} tone="warn" testId="reject-sheet" title={t("rejectTitle")}
        footer={(
          <>
            <button type="button" className="btn btn-ghost" onClick={() => setRejectOpen(false)} data-testid="reject-cancel">{t("cancel")}</button>
            <button type="button" className="btn btn-outline-danger" onClick={confirmReject} data-testid="reject-confirm">{t("rejectConfirm")}</button>
          </>
        )}>
        <div className={r.sheetBody}>
          <div>
            <Chips label={t("rejectWhy")} multi={false} items={REJECT_CHIPS.map((id) => ({ id, label: t(CHIP_KEY[id]) }))} selected={chip ? [chip] : []}
              onToggle={(id) => { setChip(id); setRejectErr(null); }} testPrefix="chip" />
          </div>
          {needClass && (
            <div>
              <Chips label={t("rejectClass")} multi={false} selected={correctCls ? [correctCls] : []}
                items={classChoices.map((c) => ({ id: c.id, label: cset.label(c.id) }))}
                onToggle={(id) => { setCorrectCls(id); setRejectErr(null); }} testPrefix="correct" />
            </div>
          )}
          <div>
            <label className={chipStyles.label} htmlFor="reject-note">{t("rejectNote")}</label>
            <input id="reject-note" className={chipStyles.note} value={note} maxLength={NOTE_MAX} onChange={(e) => setNote(e.target.value)}
              placeholder={t("rejectNotePlaceholder")} data-testid="reject-note" />
          </div>
          {rejectErr && <p className={chipStyles.err} role="alert" data-testid="reject-error">{t(rejectErr)}</p>}
        </div>
      </Sheet>
    </div>
  );
}

function FixBadge({ badge, unchanged }: { badge: Badge; unchanged: boolean }) {
  const { t } = useApp();
  let cls = "", text = "", icon: React.ReactNode = null, tid = "fix-badge-idle";
  if (badge.state === "ready" && !unchanged) {
    const minor = badge.severity === "minor";
    cls = minor ? r.minor : r.major; tid = minor ? "fix-badge-minor" : "fix-badge-major";
    text = minor ? t("badgeMinor") : t("badgeMajor");
    icon = minor
      ? <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7" /></svg>
      : <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M12 3l10 18H2z" /><path d="M12 10v5M12 18v.01" /></svg>;
  } else if (badge.state === "checking" && !unchanged) {
    text = t("badgeChecking"); tid = "fix-badge-checking";
    icon = <svg className={r.spin} width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" aria-hidden="true"><path d="M12 3a9 9 0 1 1-9 9" /></svg>;
  } else if (badge.state === "error" && !unchanged) {
    cls = r.err; text = t("badgeError"); tid = "fix-badge-error";
    icon = <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" /></svg>;
  } else {
    text = t("fixNoChange");
  }
  return <p className={`${r.badge} ${cls}`} role="status" aria-live="polite" data-testid="fix-badge" data-badge={tid.replace("fix-badge-", "")}>{icon}<span>{text}</span></p>;
}
