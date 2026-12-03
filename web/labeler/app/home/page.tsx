"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { useApp } from "@/components/AppProvider";
import { FeedbackCard } from "@/components/FeedbackCard";
import { CardSkeleton } from "@/components/Skeleton";
import { ApiError, getMe, type WorkerStatusView } from "@/lib/api";
import type { MsgKey } from "@/lib/i18n";
import { KEYS, lsGet } from "@/lib/storage";
import s from "./home.module.css";

const CAN_LABEL = new Set(["trial", "standard", "probation", "flagged", "reviewer"]);
const TONE: Record<string, string> = {
  trial: s.toneInfo, standard: s.toneOk, reviewer: s.toneOk, probation: s.toneWarn, flagged: s.toneWarn,
  cut_off: s.toneBad, trial_failed: s.toneBad,
};

function StatusIcon({ status }: { status: string }) {
  const ok = status === "standard" || status === "reviewer";
  const warn = status === "probation" || status === "flagged";
  const bad = status === "cut_off" || status === "trial_failed";
  return (
    <span className={s.icon} aria-hidden="true">
      <svg width="20" height="20" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
        {ok && <path d="M5 10.5l3.2 3.2L15 7" />}
        {warn && <><path d="M10 5.5v5.5" /><path d="M10 14.5v.01" /></>}
        {bad && <path d="M6 6l8 8M14 6l-8 8" />}
        {!ok && !warn && !bad && <><circle cx="10" cy="10" r="6.5" /><path d="M10 6.8V10l2.2 1.6" /></>}
      </svg>
    </span>
  );
}

export default function Home() {
  const { t, workerId, signOut, trialSize, refreshMe } = useApp();
  const router = useRouter();
  const [me, setMe] = useState<WorkerStatusView | null>(null);
  const TRIAL_SIZE = me?.trial_size ?? trialSize;
  const [err, setErr] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(true);
  // Children only render after AppProvider mounts (client side), so localStorage is readable here.
  const [onboarded, setOnboarded] = useState(() => !!workerId && !!lsGet(KEYS.onboarded(workerId)));

  const load = useCallback(async () => {
    if (!workerId) return;
    setLoading(true);
    setErr(null);
    try { setMe(await getMe(workerId)); void refreshMe(); } catch (e) { setErr(e as ApiError); } finally { setLoading(false); }
  }, [workerId, refreshMe]);

  useEffect(() => { if (!workerId) router.replace("/signin"); else void load(); }, [workerId, load, router]);
  useEffect(() => { if (workerId) setOnboarded(!!lsGet(KEYS.onboarded(workerId))); }, [workerId]);
  if (!workerId) return null;

  return (
    <div className={`stack ${s.page}`}>
      <div className="row spread">
        <h1>{t("hello")}</h1>
        <button type="button" className="btn btn-ghost" onClick={load} disabled={loading}>
          <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round"><path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9" /><path d="M13.5 2.5v3h-3" /></svg>
          {t("refresh")}
        </button>
      </div>

      <FeedbackCard />

      <section className={`${s.onboarding} ${onboarded ? s.onboardingDone : ""}`} data-testid="onboarding-card" aria-labelledby="ob-title">
        <div className={s.onboardingText}>
          {onboarded ? (
            <>
              <h2 id="ob-title" className={s.onboardingTitle} data-testid="onboarding-completed">{t("onboardingDone")}</h2>
              <p className="muted small">{t("onboardingDoneBody")}</p>
            </>
          ) : (
            <>
              <h2 id="ob-title" className={s.onboardingTitle}>{t("onboardingTitle")}</h2>
              <p className={s.onboardingBody}>{t("onboardingBody")}</p>
            </>
          )}
        </div>
        <Link href="/onboarding" className={onboarded ? "btn btn-ghost" : "btn"} data-testid="onboarding-start">
          {t("onboardingStart")}
        </Link>
      </section>

      {loading && !me && <CardSkeleton />}

      {err && (
        <div className="banner banner-error stack" role="alert">
          <span>{err.status === 0 ? t("networkError") : t("couldNotLoadStatus")}</span>
          <span className="small mono">{t("errorCode")}: {err.code}</span>
          <div><button type="button" className="btn" onClick={load}>{t("tryAgain")}</button></div>
        </div>
      )}

      {me && (
        <section className={`card stack ${s.status} ${TONE[me.status] ?? ""}`} data-testid="status-card" aria-labelledby="st">
          <div className={s.statusHead}>
            <StatusIcon status={me.status} />
            <h2 id="st" className={s.statusName}>{t(`status_${me.status}` as MsgKey)}</h2>
            {me.flagged && me.status !== "flagged" && <span className={s.flag}>{t("status_flagged")}</span>}
          </div>
          <p className={s.explain}>{t(`explain_${me.status}` as MsgKey, { total: TRIAL_SIZE })}</p>

          {me.status === "trial" && (
            <div className={s.trial}>
              <div className="row spread small">
                <span className="muted">{t("trialProgress")}</span>
                <strong data-testid="trial-progress">{me.trial_passes} / {TRIAL_SIZE}</strong>
              </div>
              <progress className={s.progress} max={TRIAL_SIZE} value={Math.min(me.trial_passes, TRIAL_SIZE)}
                aria-label={t("trialProgress")} />
            </div>
          )}
          {me.status !== "trial" && me.status !== "trial_failed" && (
            <dl className={s.stats}>
              <div><dt>{t("checksPassed")}</dt><dd>{me.checks_passed}</dd></div>
              <div><dt>{t("checksFailed")}</dt><dd>{me.checks_failed}</dd></div>
            </dl>
          )}
        </section>
      )}

      {me && CAN_LABEL.has(me.status) && (
        <Link href="/label" className="btn btn-big" data-testid="start-labeling">{t("startLabeling")}</Link>
      )}
      {me && me.status === "reviewer" && (
        <Link href="/review" className="btn btn-big btn-ghost" data-testid="start-reviewing">{t("startReviewing")}</Link>
      )}
      {me && me.status === "reviewer" && (
        <Link href="/calls" className="btn btn-big btn-ghost" data-testid="open-calls">{t("homeCalls")}</Link>
      )}
      {me && (
        <Link href="/work" className="btn btn-big btn-ghost" data-testid="open-work">{t("homeWork")}</Link>
      )}

      <div className={`card ${s.who}`}>
        <div className={s.whoText}>
          <span className="small muted">{t("workerId")}</span>
          <span className="mono">{workerId}</span>
        </div>
        <button type="button" className="btn btn-ghost" onClick={() => { signOut(); if (process.env.NEXT_PUBLIC_DEMO_MODE === "1") void fetch("/api/demo/logout", { method: "POST" }); router.replace("/signin"); }}>{t("signOut")}</button>
      </div>
    </div>
  );
}
