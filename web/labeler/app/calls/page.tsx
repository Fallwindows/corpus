"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { useApp } from "@/components/AppProvider";
import { CardSkeleton } from "@/components/Skeleton";
import { ApiError, getReviewerCalls, type ReviewerCallItem, type ReviewerCalls } from "@/lib/api";
import type { MsgKey } from "@/lib/i18n";
import { ago } from "@/lib/time";
import s from "./calls.module.css";

const YOU: Record<string, MsgKey> = { reject: "youRejected", fix: "youFixed" };
const CHOICE: Record<string, MsgKey> = { overturn: "aaOverturn", keep_original: "aaKeepOriginal", both_wrong: "aaBothWrong" };

function Call({ c }: { c: ReviewerCallItem }) {
  const { t, lang } = useApp();
  return (
    <li className={`card ${s.call}`} data-testid="call" data-call={c.call}>
      <div className={s.top}>
        <span className={s.you}><span aria-hidden="true">{c.call === "reject" ? "✗" : "✏"}</span> {t(YOU[c.call] ?? "youRejected")}</span>
        <span className={s.when}>{ago(c.decided_at, lang)}</span>
      </div>
      <p className={s.action}>{t((c.admin_choice && CHOICE[c.admin_choice]) || "aaOther")}</p>
      <p className={s.note} data-testid="admin-note">
        <span className={s.noteLabel}>{t("adminNote")}</span>
        {c.admin_note || t("adminNoNote")}
      </p>
    </li>
  );
}

export default function CallsPage() {
  const { t, workerId } = useApp();
  const router = useRouter();
  const [data, setData] = useState<ReviewerCalls | null>(null);
  const [err, setErr] = useState<ApiError | null>(null);
  const load = useCallback(async () => {
    if (!workerId) return;
    setErr(null);
    try { setData(await getReviewerCalls(workerId)); } catch (e) { setErr(e as ApiError); }
  }, [workerId]);
  useEffect(() => { if (!workerId) router.replace("/signin"); else void load(); }, [workerId, load, router]);
  if (!workerId) return null;
  const sum = data?.summary;
  const pct = (v: number | null | undefined) => Math.round((v ?? 0) * 100);

  return (
    <div className={`stack ${s.page}`}>
      <div className={s.nav}>
        <h1 style={{ margin: 0 }}>{t("callsTitle")}</h1>
        <Link href="/review" className="btn btn-ghost">{t("startReviewing")}</Link>
      </div>
      {err && (
        <div className="banner banner-error stack" role="alert">
          <span>{err.status === 403 ? t("notAllowed") : err.status === 0 ? t("networkError") : t("genericError")}</span>
          <div><button type="button" className="btn" onClick={() => void load()}>{t("tryAgain")}</button></div>
        </div>
      )}
      {!data && !err && <CardSkeleton />}
      {data && sum && (
        <>
          <section className={`card ${s.rate}`} data-testid="upheld-rate">
            {sum.upheld_rate === null ? <p className="muted">{t("callsRateNone")}</p> : (
              <>
                <p className={s.pct} data-testid="upheld-pct">{t("callsRate", { pct: pct(sum.upheld_rate) })}</p>
                <progress className={s.bar} max={sum.calls} value={sum.upheld} aria-hidden="true" />
                <p className="muted small">{t("callsCount", { upheld: sum.upheld, graded: sum.calls })}</p>
                {sum.last100_upheld_rate !== null && sum.last100_calls > 0 && sum.last100_calls !== sum.calls && (
                  <p className="muted small">{t("callsLast", { n: sum.last100_calls, pct: pct(sum.last100_upheld_rate) })}</p>
                )}
                {sum.below_threshold && <p className="banner banner-warn" data-testid="below-threshold">{t("callsBelow", { n: sum.last100_calls })}</p>}
              </>
            )}
          </section>
          <h2 style={{ margin: "4px 0 0", fontSize: "1.1rem" }}>{t("callsListTitle")}</h2>
          {data.items.length === 0 ? <p className="muted" data-testid="calls-empty">{t("callsNone")}</p> : (
            <ul className={s.list} data-testid="calls-list">{data.items.map((c) => <Call key={c.task_ref} c={c} />)}</ul>
          )}
        </>
      )}
    </div>
  );
}
