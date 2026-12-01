"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, claim, LEASE_LOST_CODES, paths, type HeldLease, type Role } from "@/lib/api";
import type { MsgKey } from "@/lib/i18n";
import type { Outcome } from "@/lib/outbox";
import { loadHeld, saveHeld } from "@/lib/storage";
import { findTaskUI } from "@/tasks/registry";
import { useApp } from "./AppProvider";
import { LeaseTimer } from "./Chrome";
import { MediaView, type MediaStatus } from "./MediaView";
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

const REASONS: MsgKey[] = ["reasonWrongClass", "reasonLoose", "reasonMissed", "reasonExtra"];

export function TaskRunner({ role }: { role: Role }) {
  const { t, workerId, projectId, outbox, toast } = useApp();
  const router = useRouter();
  const [phase, setPhase] = useState<Phase>({ p: "loading" });
  const [lease, setLease] = useState<HeldLease | null>(null);
  const [draft, setDraft] = useState<unknown>(null);
  const [notice, setNotice] = useState<MsgKey | null>(null);
  const [busy, setBusy] = useState<null | "submit" | "skip">(null);
  const [busyMsg, setBusyMsg] = useState<MsgKey | null>(null);
  const [reason, setReason] = useState("");
  const [reasonErr, setReasonErr] = useState(false);
  const [leaseWarn, setLeaseWarn] = useState(false);
  const [media, setMedia] = useState<MediaStatus>("loading");
  const claiming = useRef(false);

  const ui = useMemo(() => (lease ? findTaskUI(lease.schema_id, lease.schema_version) : null), [lease]);
  const canLabelMedia = !!(ui && lease && ui.mediaTypes.includes(lease.asset.media_type));

  const hold = useCallback((l: HeldLease | null, d: unknown) => {
    if (workerId) saveHeld(workerId, role, l ? { lease: l, draft: d } : null);
  }, [workerId, role]);

  const next = useCallback(async () => {
    if (!workerId || claiming.current) return;
    claiming.current = true;
    setPhase({ p: "loading" });
    setLease(null);
    setReason("");
    setReasonErr(false);
    try {
      for (let i = 0; ; i++) {
        try {
          const l = await claim(workerId, projectId, role);
          if (!l) { hold(null, null); setPhase({ p: "empty" }); return; }
          const u = findTaskUI(l.schema_id, l.schema_version);
          const d = u ? u.emptyDraft(l.asset) : null;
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
  }, [workerId, projectId, role, hold]);

  // Resume an open task after reload, else claim.
  useEffect(() => {
    if (!workerId) { router.replace("/signin"); return; }
    const h = loadHeld(workerId, role);
    if (h && h.lease.project_id === projectId && Date.parse(h.lease.expires_at) - (Date.now() + h.lease.clock_offset_ms) > 5_000) {
      setLease(h.lease);
      const u = findTaskUI(h.lease.schema_id, h.lease.schema_version);
      setDraft(h.draft ?? (u ? u.emptyDraft(h.lease.asset) : null));
      setPhase({ p: "task" });
    } else {
      void next();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workerId, role]);

  const onDraft = useCallback((d: unknown) => { setDraft(d); if (lease) hold(lease, d); }, [lease, hold]);

  const onExpire = useCallback(() => {
    hold(null, null);
    setPhase({ p: "expired" });
  }, [hold]);

  /** Common handling of an outbox outcome for submit/decide. */
  const finish = useCallback(async (o: Outcome) => {
    if (o.type === "done") {
      toast("ok", o.replayed ? t("replayed") : t("submitted"));
      hold(null, null);
      setNotice(null);
      await next();
    } else if (o.type === "queued") {
      toast("warn", t("queuedOffline"));
      hold(null, null);
      setNotice(null);
      await next();
    } else if (o.status === 409 && LEASE_LOST_CODES.has(o.code) || o.status === 404) {
      hold(null, null);
      setNotice("leaseLost");
      await next();
    } else if (o.status === 403) {
      hold(null, null);
      setPhase({ p: "error", msg: "notAllowed", code: o.code });
    } else {
      toast("error", `${t("genericError")} (${o.code}: ${o.message})`);
    }
  }, [hold, next, t, toast]);

  const submitLabel = useCallback(async () => {
    if (!lease || !ui || !workerId || busy || phase.p !== "task" || !(media === "ok" || media === "placeholder")) return;
    const ck = ui.confirmKey?.(draft as never);
    if (ck && !window.confirm(t(ck as MsgKey))) return;
    setBusy("submit");
    setBusyMsg("submitting");
    try {
      const entry = outbox.create({
        workerId, kind: "submit", taskRef: lease.task_ref, path: paths.submit(lease.task_ref),
        body: {
          lease_token: lease.lease_token, schema_id: lease.schema_id, schema_version: lease.schema_version,
          payload: ui.toPayload(draft as never, lease.asset),
        },
      });
      const o = await sendShowingRetries(entry);
      await finish(o);
    } finally {
      setBusy(null);
      setBusyMsg(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lease, ui, workerId, busy, phase.p, draft, outbox, finish, t]);

  const decide = useCallback(async (decision: "approve" | "reject") => {
    if (!lease || !workerId || busy || phase.p !== "task") return;
    const r = reason.trim();
    if (decision === "reject" && !r) { setReasonErr(true); document.getElementById("reason")?.focus(); return; }
    setBusy("submit");
    setBusyMsg("submitting");
    try {
      const entry = outbox.create({
        workerId, kind: "decide", taskRef: lease.task_ref, path: paths.decide(lease.task_ref),
        body: { lease_token: lease.lease_token, decision, reason: r || null },
      });
      await finish(await sendShowingRetries(entry));
    } finally {
      setBusy(null);
      setBusyMsg(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lease, workerId, busy, phase.p, reason, outbox, finish]);

  /** outbox.send, but surface "server busy" while it backs off inline on 503. */
  const sendShowingRetries = (entry: ReturnType<typeof outbox.create>) =>
    outbox.send(entry, { onRetry: () => setBusyMsg("serverBusy") });

  const skip = useCallback(async () => {
    if (!lease || !workerId || busy) return;
    setBusy("skip");
    try {
      if (phase.p === "task") {
        const entry = outbox.create({
          workerId, kind: "release", taskRef: lease.task_ref, path: paths.release(lease.task_ref),
          body: { lease_token: lease.lease_token },
        });
        await outbox.send(entry); // any outcome: the lease is ours to drop (expires anyway)
      }
      hold(null, null);
      setNotice(null);
      await next();
    } finally {
      setBusy(null);
    }
  }, [lease, workerId, busy, phase.p, outbox, hold, next]);

  if (!workerId) return null;

  if (phase.p === "loading") {
    return <div className={`card ${s.center}`} aria-busy="true" data-testid="loading">{t("loading")}</div>;
  }
  if (phase.p === "empty") {
    return (
      <div className={`card stack ${s.center}`} data-testid="empty">
        <svg width="72" height="72" viewBox="0 0 72 72" aria-hidden="true"><circle cx="36" cy="36" r="34" fill="var(--accent-soft)" /><path d="M22 38l9 9 19-21" stroke="var(--accent)" strokeWidth="6" fill="none" strokeLinecap="round" strokeLinejoin="round" /></svg>
        <h1>{t("noWorkTitle")}</h1>
        <p className="muted">{t("noWorkBody")}</p>
        <div className="row" style={{ justifyContent: "center" }}>
          <button type="button" className="btn" onClick={() => void next()}>{t("checkAgain")}</button>
          <Link href="/home" className="btn btn-ghost">{t("back")}</Link>
        </div>
      </div>
    );
  }
  if (phase.p === "error") {
    return (
      <div className={`card stack ${s.center}`} role="alert" data-testid="error">
        <h1>{t(phase.msg)}</h1>
        {phase.code && <p className="small muted mono">{t("errorCode")}: {phase.code}</p>}
        <div className="row" style={{ justifyContent: "center" }}>
          {phase.msg !== "notAllowed" && <button type="button" className="btn" onClick={() => void next()}>{t("tryAgain")}</button>}
          <Link href="/home" className="btn btn-ghost">{t("back")}</Link>
        </div>
      </div>
    );
  }

  if (!lease) return null;
  const expired = phase.p === "expired";
  const mediaReady = media === "ok" || media === "placeholder";
  const isReview = role === "reviewer";

  return (
    <div className={`stack ${s.wrap}`} data-testid={isReview ? "review-task" : "label-task"}>
      {notice && <div className="banner banner-warn" role="status" data-testid="notice">{t(notice)}</div>}
      <div className={`row spread ${s.head}`}>
        <h1>{isReview ? t("reviewTitle") : t("task")}</h1>
        {!expired && <LeaseTimer expiresAt={lease.expires_at} offsetMs={lease.clock_offset_ms} onExpire={onExpire} onWarn={setLeaseWarn} />}
      </div>
      {!expired && leaseWarn && (
        <div className="banner banner-warn" role="alert" data-testid="lease-warning">{t("leaseWarning")}</div>
      )}
      {expired && (
        <div className="banner banner-error row spread" role="alert" data-testid="expired">
          <span>{t("leaseExpired")}</span>
          <button type="button" className="btn" onClick={() => void next()}>{t("next")}</button>
        </div>
      )}
      {isReview && <p className="muted">{t("reviewHelp")}</p>}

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
          ) : isReview ? (
            <ui.Viewer key={lease.task_ref} asset={lease.asset} workerId={workerId} payload={lease.label_under_review} onMediaStatus={setMedia} />
          ) : (
            <ui.Editor key={lease.task_ref} asset={lease.asset} workerId={workerId} draft={draft as never} onChange={onDraft} onMediaStatus={setMedia}
              onSubmitShortcut={() => void submitLabel()} disabled={expired || !!busy} />
          )}
          <p className="small muted">{t("mediaProtected")}</p>
        </div>

        {isReview && ui && canLabelMedia && !expired && (
          <div className={`card stack ${s.side}`}>
            <label className="field" htmlFor="reason">{t("reason")}</label>
            <div className="row" style={{ gap: 6 }}>
              {REASONS.map((k) => (
                <button key={k} type="button" className="btn btn-ghost" style={{ minHeight: 40 }}
                  onClick={() => { setReason((r) => (r ? `${r}; ${t(k)}` : t(k))); setReasonErr(false); }}>
                  {t(k)}
                </button>
              ))}
            </div>
            <textarea id="reason" value={reason} maxLength={2000} placeholder={t("reasonPlaceholder")}
              onChange={(e) => { setReason(e.target.value); setReasonErr(false); }}
              aria-invalid={reasonErr} aria-describedby={reasonErr ? "reason-err" : undefined} data-testid="reason" />
            {reasonErr && <p id="reason-err" className="error small">{t("reasonRequired")}</p>}
          </div>
        )}
      </div>

      <div className="actionbar">
        <button type="button" className="btn btn-ghost" onClick={() => void skip()} disabled={!!busy} data-testid="skip">
          {expired ? t("next") : t("skip")}
        </button>
        {!expired && ui && canLabelMedia && (isReview ? (
          <>
            <button type="button" className="btn btn-outline-danger" onClick={() => void decide("reject")} disabled={!!busy || !mediaReady} data-testid="reject">
              {t("reject")}
            </button>
            <button type="button" className="btn" onClick={() => void decide("approve")} disabled={!!busy || !mediaReady} data-testid="approve">
              {busy === "submit" && busyMsg ? t(busyMsg) : t("approve")}
            </button>
          </>
        ) : (
          <button type="button" className="btn" onClick={() => void submitLabel()} disabled={!!busy || !mediaReady} data-testid="submit">
            {busy === "submit" && busyMsg ? t(busyMsg) : t("submit")}
          </button>
        ))}
      </div>
    </div>
  );
}
