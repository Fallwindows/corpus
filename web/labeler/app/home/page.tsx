"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { useApp } from "@/components/AppProvider";
import { ApiError, getMe, type WorkerStatusView } from "@/lib/api";
import type { MsgKey } from "@/lib/i18n";
import s from "./home.module.css";

/** v0: the API does not expose the project's trial_size; behavior.md §12 default. */
const TRIAL_SIZE = Number(process.env.NEXT_PUBLIC_TRIAL_SIZE || 100);

const CAN_LABEL = new Set(["trial", "standard", "probation", "flagged", "reviewer"]);
const TONE: Record<string, string> = {
  trial: s.toneInfo, standard: s.toneOk, reviewer: s.toneOk, probation: s.toneWarn, flagged: s.toneWarn,
  cut_off: s.toneBad, trial_failed: s.toneBad,
};

export default function Home() {
  const { t, workerId, signOut } = useApp();
  const router = useRouter();
  const [me, setMe] = useState<WorkerStatusView | null>(null);
  const [err, setErr] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    if (!workerId) return;
    setLoading(true);
    setErr(null);
    try { setMe(await getMe(workerId)); } catch (e) { setErr(e as ApiError); } finally { setLoading(false); }
  }, [workerId]);

  useEffect(() => { if (!workerId) router.replace("/signin"); else void load(); }, [workerId, load, router]);
  if (!workerId) return null;

  return (
    <div className="stack" style={{ maxWidth: 640, margin: "0 auto" }}>
      <div className="row spread">
        <h1>{t("hello")}</h1>
        <button type="button" className="btn btn-ghost" onClick={load} disabled={loading}>{t("refresh")}</button>
      </div>

      {loading && !me && <div className={`card ${s.skeleton}`} aria-busy="true">{t("loading")}</div>}

      {err && (
        <div className="banner banner-error stack" role="alert">
          <span>{err.status === 0 ? t("networkError") : t("couldNotLoadStatus")}</span>
          <span className="small mono">{t("errorCode")}: {err.code}</span>
          <div><button type="button" className="btn" onClick={load}>{t("tryAgain")}</button></div>
        </div>
      )}

      {me && (
        <section className={`card stack ${s.status} ${TONE[me.status] ?? ""}`} data-testid="status-card" aria-labelledby="st">
          <div className="row spread">
            <h2 id="st" className={s.statusName}>{t(`status_${me.status}` as MsgKey)}</h2>
            {me.flagged && me.status !== "flagged" && <span className={s.flag}>{t("status_flagged")}</span>}
          </div>
          <p>{t(`explain_${me.status}` as MsgKey, { total: TRIAL_SIZE })}</p>

          {me.status === "trial" && (
            <div className="stack" style={{ gap: 6 }}>
              <div className="row spread small">
                <span>{t("trialProgress")}</span>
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

      <div className={`card ${s.who}`}>
        <span className="small muted">{t("workerId")}</span>
        <span className="mono">{workerId}</span>
        <button type="button" className="btn btn-ghost" onClick={() => { signOut(); if (process.env.NEXT_PUBLIC_DEMO_MODE === "1") void fetch("/api/demo/logout", { method: "POST" }); router.replace("/signin"); }}>{t("signOut")}</button>
      </div>
    </div>
  );
}
