"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, LEASE_LOST_CODES, paths, type HeldLease, type Role, type SkipReason } from "@/lib/api";
import { briefOf } from "@/lib/classes";
import type { MsgKey } from "@/lib/i18n";
import type { Outcome } from "@/lib/outbox";
import { loadHeld, saveHeld } from "@/lib/storage";
import { findTaskUI } from "@/tasks/registry";
import type { TaskCtx } from "@/tasks/types";
import { useApp } from "./AppProvider";
import { LeaseTimer } from "./Chrome";
import { DockProvider } from "./Dock";
import { firstTimeFor, hasInstructions, InstructionsDrawer } from "./Instructions";
import { MediaView, type MediaStatus } from "./MediaView";
import { Sheet } from "./Sheet";
import { TaskSkeleton } from "./Skeleton";
import { SkipSheet } from "./SkipSheet";
import { SubmitResult, type Result } from "./SubmitResult";
import { useLeasePrefetch } from "./useLeasePrefetch";
import s from "./TaskRunner.module.css";

type Phase =
  | { p: "loading" }
  | { p: "task" }
  | { p: "expired" }
  | { p: "empty" }
  | { p: "error"; msg: MsgKey; code?: string };

const CLAIM_RETRIES = 3;

function claimErrorKey(e: ApiError): MsgKey {
  if (e.status === 0) return "networkError";
  if (e.status === 403) return "notAllowed";
  if (e.status === 429) return "tooManyLeases";
  if (e.status >= 500) return "serverBusy";
  return "genericError";
}

/**
 * The lease's asset, with the 1280 px work rendition attached. The plan says "the lease sends it as
 * work_url"; until the contract settles, accept it on the asset or on the lease itself.
 */
function assetOf(l: HeldLease) {
  const top = (l as HeldLease & { work_url?: string | null }).work_url;
  const own = (l.asset as typeof l.asset & { work_url?: string | null }).work_url;
  return own || !top ? l.asset : { ...l.asset, work_url: top };
}

/** One task ahead (the labeler holds at most 3 leases; one spare keeps the next card instant). */
const LABEL_AHEAD = 1;

export function TaskRunner({ role }: { role: Role }) {
  const { t, workerId, projectId, outbox } = useApp();
  const { take, topUp } = useLeasePrefetch(role, LABEL_AHEAD);
  const router = useRouter();
  const [phase, setPhase] = useState<Phase>({ p: "loading" });
  const [lease, setLease] = useState<HeldLease | null>(null);
  const [draft, setDraft] = useState<unknown>(null);
  const [busy, setBusy] = useState<null | "submit" | "skip">(null);
  const [busyMsg, setBusyMsg] = useState<MsgKey | null>(null);
  const [skipOpen, setSkipOpen] = useState(false);
  const [leaseWarn, setLeaseWarn] = useState(false);
  const [media, setMedia] = useState<MediaStatus>("loading");
  const [result, setResult] = useState<Result | null>(null);
  const [hint, setHint] = useState<MsgKey | null>(null);
  const [confirmKey, setConfirmKey] = useState<MsgKey | null>(null);
  const [instrOpen, setInstrOpen] = useState(false);
  const [dockEl, setDockEl] = useState<HTMLDivElement | null>(null);
  const claiming = useRef(false);

  const ui = useMemo(() => (lease ? findTaskUI(lease.schema_id, lease.schema_version) : null), [lease]);
  const project = useMemo(() => briefOf(lease), [lease]);
  const ctx: TaskCtx | null = useMemo(
    () => (lease ? { asset: assetOf(lease), project, schemaVersion: lease.schema_version } : null), [lease, project]);
  const canLabelMedia = !!(ui && lease && ui.mediaTypes.includes(lease.asset.media_type));

  const hold = useCallback((l: HeldLease | null, d: unknown) => {
    if (workerId) saveHeld(workerId, role, l ? { lease: l, draft: d } : null);
  }, [workerId, role]);

  const next = useCallback(async () => {
    if (!workerId || claiming.current) return;
    claiming.current = true;
    setPhase({ p: "loading" });
    setLease(null);
    setSkipOpen(false);
    setHint(null);
    try {
      for (let i = 0; ; i++) {
        try {
          const l = await take();
          if (!l) { hold(null, null); setPhase({ p: "empty" }); return; }
          const u = findTaskUI(l.schema_id, l.schema_version);
          const d = u ? u.emptyDraft({ asset: l.asset, project: briefOf(l), schemaVersion: l.schema_version }) : null;
          setLease(l); setDraft(d); hold(l, d);
          setPhase({ p: "task" });
          return;
        } catch (e) {
          const err = e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e));
          if (err.status >= 500 && i < CLAIM_RETRIES) {
            await new Promise((r) => setTimeout(r, Math.max(err.retryAfterMs ?? 0, 500 * 2 ** i)));
            continue;
          }
          setPhase({ p: "error", msg: claimErrorKey(err), code: err.code });
          return;
        }
      }
    } finally {
      claiming.current = false;
    }
  }, [workerId, take, hold]);

  // A new screen starts at the top (the home screen above it is longer than a phone).
  useEffect(() => { window.scrollTo(0, 0); }, []);

  // Resume an open task after reload, else claim.
  useEffect(() => {
    if (!workerId) { router.replace("/signin"); return; }
    const h = loadHeld(workerId, role);
    if (h && h.lease.project_id === projectId && Date.parse(h.lease.expires_at) - (Date.now() + h.lease.clock_offset_ms) > 5_000) {
      setLease(h.lease);
      const u = findTaskUI(h.lease.schema_id, h.lease.schema_version);
      setDraft(h.draft ?? (u ? u.emptyDraft({ asset: h.lease.asset, project: briefOf(h.lease), schemaVersion: h.lease.schema_version }) : null));
      setPhase({ p: "task" });
      void topUp();
    } else {
      void next();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workerId, role]);

  // Instructions open by themselves on the first task of a project (per worker + project + config version).
  useEffect(() => {
    if (!lease || !workerId) return;
    if (firstTimeFor(workerId, lease.project_id, project)) setInstrOpen(true);
  }, [lease, workerId, project]);

  // "Sent" / "Saved" fade after a while; "Not accepted" stays until the next action.
  useEffect(() => {
    if (!result || result.state === "rejected") return;
    const id = setTimeout(() => setResult(null), 6_000);
    return () => clearTimeout(id);
  }, [result]);

  const onDraft = useCallback((d: unknown) => {
    setDraft(d); setHint(null);
    if (lease) hold(lease, d);
  }, [lease, hold]);

  const onExpire = useCallback(() => {
    hold(null, null);
    setPhase({ p: "expired" });
  }, [hold]);

  /** Every submit/decide ends in one of three states: sent, saved on the phone, or not accepted (with why). */
  const finish = useCallback(async (o: Outcome) => {
    if (o.type === "done") {
      setResult(o.late ? { state: "late" } : { state: "sent", replayed: o.replayed });
      hold(null, null);
      await next();
    } else if (o.type === "queued") {
      setResult({ state: "saved" });
      hold(null, null);
      await next();
    } else if (o.status === 409 && LEASE_LOST_CODES.has(o.code) || o.status === 404) {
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

  /** outbox.send, but surface "server busy" while it backs off inline on 503. */
  const sendShowingRetries = useCallback((entry: ReturnType<typeof outbox.create>) =>
    outbox.send(entry, { onRetry: () => setBusyMsg("serverBusy") }), [outbox]);

  const doSubmit = useCallback(async () => {
    if (!lease || !ui || !ctx || !workerId) return;
    setBusy("submit");
    setBusyMsg("submitting");
    setResult(null);
    try {
      const entry = outbox.create({
        workerId, kind: "submit", taskRef: lease.task_ref, path: paths.submit(lease.task_ref),
        body: {
          lease_token: lease.lease_token, schema_id: lease.schema_id, schema_version: lease.schema_version,
          payload: ui.toPayload(draft as never, ctx),
        },
      });
      await finish(await sendShowingRetries(entry));
    } finally {
      setBusy(null);
      setBusyMsg(null);
    }
  }, [lease, ui, ctx, workerId, draft, outbox, finish, sendShowingRetries]);

  const submitLabel = useCallback(async () => {
    if (!lease || !ui || !ctx || !workerId || busy || phase.p !== "task" || !(media === "ok" || media === "placeholder")) return;
    const bk = ui.blockKey?.(draft as never, ctx);
    if (bk) { setHint(bk); return; }
    const ck = ui.confirmKey?.(draft as never, ctx);
    if (ck) { setConfirmKey(ck); return; }
    await doSubmit();
  }, [lease, ui, ctx, workerId, busy, phase.p, media, draft, doSubmit]);

  const skip = useCallback(async (reason?: SkipReason) => {
    if (!lease || !workerId || busy) return;
    setSkipOpen(false);
    setBusy("skip");
    setResult(null);
    try {
      if (phase.p === "task") {
        const entry = outbox.create({
          workerId, kind: "release", taskRef: lease.task_ref, path: paths.release(lease.task_ref),
          body: { lease_token: lease.lease_token, ...(reason ? { skip: true, reason } : {}) },
        });
        const o = await outbox.send(entry); // any outcome: the lease is ours to drop (expires anyway)
        // Practice (gold) tasks cannot be skipped (409 INVALID_STATE), and a trial worker must not be able to tell
        // which tasks are practice: quietly give it back with a plain release instead.
        if (reason && o.type === "failed" && o.code === "INVALID_STATE") {
          await outbox.send(outbox.create({
            workerId, kind: "release", taskRef: lease.task_ref, path: paths.release(lease.task_ref), body: { lease_token: lease.lease_token },
          }));
        }
      }
      hold(null, null);
      await next();
    } finally {
      setBusy(null);
    }
  }, [lease, workerId, busy, phase.p, outbox, hold, next]);

  if (!workerId) return null;

  if (phase.p === "loading") {
    return (
      <div className={s.wrap}>
        {result && <SubmitResult result={result} onDismiss={() => setResult(null)} />}
        <TaskSkeleton />
      </div>
    );
  }
  if (phase.p === "empty") {
    return (
      <div className={`stack ${s.wrap}`}>
        {result && <SubmitResult result={result} onDismiss={() => setResult(null)} />}
        <div className={`card stack ${s.center}`} data-testid="empty">
          <svg width="64" height="64" viewBox="0 0 64 64" aria-hidden="true"><circle cx="32" cy="32" r="32" fill="var(--tint)" /><path d="M20 33l8 8 16-18" stroke="var(--blue)" strokeWidth="4" fill="none" strokeLinecap="round" strokeLinejoin="round" /></svg>
          <h1 className={s.stateTitle}>{t("noWorkTitle")}</h1>
          <p className="muted">{t("noWorkBody")}</p>
          <div className={s.actions}>
            <button type="button" className="btn" onClick={() => void next()}>{t("checkAgain")}</button>
            <Link href="/home" className="btn btn-ghost">{t("back")}</Link>
          </div>
        </div>
      </div>
    );
  }
  if (phase.p === "error") {
    return (
      <div className={`stack ${s.wrap}`}>
      {result && <SubmitResult result={result} onDismiss={() => setResult(null)} />}
      <div className={`card stack ${s.center}`} role="alert" data-testid="error">
        <svg width="64" height="64" viewBox="0 0 64 64" aria-hidden="true"><circle cx="32" cy="32" r="32" fill="var(--danger-tint)" /><path d="M32 19v17" stroke="var(--danger)" strokeWidth="4" strokeLinecap="round" /><circle cx="32" cy="45" r="2.6" fill="var(--danger)" /></svg>
        <h1 className={s.stateTitle}>{t(phase.msg)}</h1>
        {phase.code && <p className="small muted mono">{t("errorCode")}: {phase.code}</p>}
        <div className={s.actions}>
          {phase.msg !== "notAllowed" && <button type="button" className="btn" onClick={() => void next()}>{t("tryAgain")}</button>}
          <Link href="/home" className="btn btn-ghost">{t("back")}</Link>
        </div>
      </div>
      </div>
    );
  }

  if (!lease || !ctx) return null;
  const expired = phase.p === "expired";
  const mediaReady = media === "ok" || media === "placeholder";
  const showInstr = hasInstructions(project) || project.classes.length > 0;

  return (
    <div className={`stack ${s.wrap} ${s.task}`} data-testid="label-task" data-schema={`${lease.schema_id}@${lease.schema_version}`}>
      <div className={`row spread ${s.head}`}>
        <div className={s.titleBox}>
          <h1 className={s.title}>{t("task")}</h1>
          {project.name && <span className={s.project}>{project.name}</span>}
        </div>
        {!expired && <LeaseTimer expiresAt={lease.expires_at} offsetMs={lease.clock_offset_ms} onExpire={onExpire} onWarn={setLeaseWarn} />}
      </div>
      {!expired && leaseWarn && (
        <div className="banner banner-warn" role="alert" data-testid="lease-warning">{t("leaseWarning")}</div>
      )}
      {expired && (
        <div className={`banner banner-error ${s.expired}`} role="alert" data-testid="expired">
          <span>{t("leaseExpired")}</span>
          <button type="button" className="btn" onClick={() => void next()}>{t("next")}</button>
        </div>
      )}

      <DockProvider el={dockEl}>
        <div className={s.body}>
          <div className={s.workspace}>
            {!ui ? (
              <>
                <MediaView asset={lease.asset} workerId={workerId} />
                <p className="banner banner-warn">{t("unsupportedTask", { schema: `${lease.schema_id}@${lease.schema_version}` })}</p>
              </>
            ) : !canLabelMedia ? (
              <>
                <MediaView asset={lease.asset} workerId={workerId} />
                <p className="banner banner-info" data-testid="video-note">{t("videoNote")}</p>
              </>
            ) : (
              <ui.Editor key={lease.task_ref} {...ctx} workerId={workerId} draft={draft as never} onChange={onDraft} onMediaStatus={setMedia}
                onSubmitShortcut={() => void submitLabel()} disabled={expired || !!busy} mode="label" />
            )}
            <p className={s.protected}>
              <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="7" width="10" height="7" rx="1.5" /><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" /></svg>
              {t("mediaProtected")}
            </p>
          </div>

          {/* Thumb zone: the tool switcher, the submit state and the main actions, always in the same place. */}
          <div className={s.dock} data-testid="dock">
            <div ref={setDockEl} className={s.dockTools} />
            {hint && <p className={s.hint} role="alert" data-testid="submit-hint">{t(hint)}</p>}
            {result && <SubmitResult result={result} onDismiss={() => setResult(null)} />}
            <div className={s.actionbar}>
              {showInstr && (
                <button type="button" className={`btn btn-ghost ${s.iconBtn}`} onClick={() => setInstrOpen(true)}
                  aria-label={t("instructions")} title={t("instructions")} data-testid="open-instructions">
                  <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M4 5.5A2.5 2.5 0 0 1 6.5 3H20v15H6.5A2.5 2.5 0 0 0 4 20.5z" /><path d="M4 20.5A2.5 2.5 0 0 0 6.5 23H20v-5" /></svg>
                </button>
              )}
              <button type="button" className="btn btn-ghost" onClick={() => (expired ? void skip() : setSkipOpen(true))} disabled={!!busy} data-testid="skip">
                {expired ? t("next") : t("skip")}
              </button>
              {!expired && ui && canLabelMedia && (
                <button type="button" className={`btn ${s.primary}`} onClick={() => void submitLabel()} disabled={!!busy || !mediaReady} data-testid="submit">
                  {busy === "submit" && busyMsg ? t(busyMsg) : t("submit")}
                </button>
              )}
            </div>
          </div>
        </div>
      </DockProvider>

      <SkipSheet open={skipOpen} onClose={() => setSkipOpen(false)} onPick={(x) => void skip(x)} />
      <InstructionsDrawer open={instrOpen} onClose={() => setInstrOpen(false)} project={project} />
      <Sheet open={!!confirmKey} onClose={() => setConfirmKey(null)} tone="warn" testId="confirm-sheet"
        title={confirmKey === "noBoxesConfirm" ? t("noBoxesTitle") : t("submit")}
        footer={(
          <>
            <button type="button" className="btn btn-ghost" onClick={() => setConfirmKey(null)} data-testid="confirm-cancel">{t("keepLabeling")}</button>
            <button type="button" className="btn" data-testid="confirm-ok"
              onClick={() => { setConfirmKey(null); void doSubmit(); }}>
              {confirmKey === "noBoxesConfirm" ? t("sendAnyway") : t("submit")}
            </button>
          </>
        )}>
        {confirmKey && <p className={s.confirmBody}>{t(confirmKey)}</p>}
      </Sheet>
    </div>
  );
}
