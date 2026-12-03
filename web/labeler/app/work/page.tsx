"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { useApp } from "@/components/AppProvider";
import { CardSkeleton } from "@/components/Skeleton";
import { StatusBadge } from "@/components/StatusBadge";
import { GoldResult, WorkDetail } from "@/components/WorkDetail";
import { ApiError, getFeedback, getFeedbackDetail, markFeedbackSeen, statusOf, type FeedbackDetail, type FeedbackItem } from "@/lib/api";
import { ago } from "@/lib/time";
import s from "./work.module.css";

const ACTIONABLE = new Set(["corrected", "rejected", "failed"]);

/** What needs a look first (corrected, not accepted, practice miss), then the good news. */
const byAttention = (a: FeedbackItem, b: FeedbackItem) => Number(ACTIONABLE.has(b.outcome)) - Number(ACTIONABLE.has(a.outcome));

/** One item's before/after (or the pass/fail of a practice task), fetched when it is shown. */
function Detail({ item }: { item: FeedbackItem }) {
  const { t, workerId } = useApp();
  const [d, setD] = useState<FeedbackDetail | null>(null);
  const [err, setErr] = useState<ApiError | null>(null);
  const load = useCallback(() => {
    if (!workerId || !item.has_detail) return;
    setErr(null); setD(null);
    getFeedbackDetail(workerId, item.task_ref).then(setD).catch((e) => setErr(e as ApiError));
  }, [workerId, item]);
  useEffect(load, [load]);
  if (!item.has_detail) return <GoldResult item={item} />;
  if (err) {
    return (
      <div className="banner banner-error stack" role="alert">
        <span>{err.status === 0 ? t("networkError") : t("workLoadError")}</span>
        <div><button type="button" className="btn" onClick={load}>{t("tryAgain")}</button></div>
      </div>
    );
  }
  return d ? <WorkDetail detail={d} /> : <CardSkeleton />;
}

function WorkInner() {
  const { t, lang, workerId, refreshMe } = useApp();
  const router = useRouter();
  const feedback = useSearchParams().get("feedback") === "1";
  const [items, setItems] = useState<FeedbackItem[] | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [err, setErr] = useState<ApiError | null>(null);
  const [open, setOpen] = useState<FeedbackItem | null>(null);
  const [step, setStep] = useState(0);
  const marked = useRef(false);

  const load = useCallback(async (more = false) => {
    if (!workerId) return;
    setErr(null);
    try {
      const page = await getFeedback(workerId, more ? cursor : null);
      if (feedback) {
        const unseen = page.items.filter((i) => !i.seen);
        setItems([...unseen].sort(byAttention));
        // Shown now, so seen now: the card on the home screen clears.
        if (unseen.length && !marked.current) {
          marked.current = true;
          const upTo = unseen.map((i) => i.updated_at).sort().at(-1);
          await markFeedbackSeen(workerId, upTo).catch(() => { marked.current = false; });
          void refreshMe();
        }
      } else {
        setItems((cur) => (more && cur ? [...cur, ...page.items] : page.items));
        setCursor(page.next_cursor);
      }
    } catch (e) { setErr(e as ApiError); }
  }, [workerId, feedback, cursor, refreshMe]);

  useEffect(() => { if (!workerId) router.replace("/signin"); else void load(); }, [workerId]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!workerId) return null;

  if (err) {
    return (
      <div className={`stack ${s.page}`}>
        <div className="banner banner-error stack" role="alert">
          <span>{err.status === 0 ? t("networkError") : t("workLoadError")}</span>
          <div><button type="button" className="btn" onClick={() => void load()}>{t("tryAgain")}</button></div>
        </div>
      </div>
    );
  }
  if (!items) return <div className={`stack ${s.page}`}><CardSkeleton /></div>;

  // Feedback: one card at a time, then back home.
  if (feedback) {
    if (items.length === 0) {
      return (
        <div className={`stack ${s.page}`}>
          <h1>{t("fbDone")}</h1>
          <Link href="/home" className="btn btn-big">{t("back")}</Link>
        </div>
      );
    }
    const it = items[Math.min(step, items.length - 1)];
    const last = step >= items.length - 1;
    return (
      <div className={`stack ${s.page}`} data-testid="feedback-view">
        <div className={s.nav}>
          <h1 style={{ margin: 0 }}>{t("workTitle")}</h1>
          <span className={s.count} data-testid="feedback-count">{t("fbOf", { i: step + 1, n: items.length })}</span>
        </div>
        <Detail key={it.task_ref} item={it} />
        <div className={s.step}>
          {last
            ? <Link href="/home" className="btn" data-testid="feedback-done">{t("fbDone")}</Link>
            : <button type="button" className="btn" onClick={() => setStep(step + 1)} data-testid="feedback-next">{t("fbNext")}</button>}
        </div>
      </div>
    );
  }

  if (open) {
    return (
      <div className={`stack ${s.page}`}>
        <button type="button" className="btn btn-ghost" style={{ alignSelf: "flex-start" }} onClick={() => setOpen(null)} data-testid="work-back">
          <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M10 3L5 8l5 5" /></svg>
          {t("backToWork")}
        </button>
        <Detail key={open.task_ref} item={open} />
      </div>
    );
  }

  return (
    <div className={`stack ${s.page}`}>
      <div className={s.nav}>
        <h1 style={{ margin: 0 }}>{t("workTitle")}</h1>
        <Link href="/home" className="btn btn-ghost">{t("back")}</Link>
      </div>
      {items.length === 0 ? <p className="muted" data-testid="work-empty">{t("workEmpty")}</p> : (
        <ul className={s.list} data-testid="work-list">
          {items.map((it) => (
            <li key={it.task_ref}>
              <button type="button" className={s.row} onClick={() => setOpen(it)} data-testid="work-row" data-status={statusOf(it)}>
                <span className={s.mid}>
                  <StatusBadge status={statusOf(it)} />
                  <span className={s.proj}>
                    {it.severity && it.outcome === "corrected" ? `${it.severity === "minor" ? t("sevMinor") : t("sevMajor")} · ` : ""}
                    {ago(it.updated_at, lang)}
                  </span>
                </span>
                {!it.seen && <span className={s.dot} role="img" aria-label="new" />}
                <svg className={s.chev} width="18" height="18" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="M6 3l5 5-5 5" /></svg>
              </button>
            </li>
          ))}
        </ul>
      )}
      {cursor && <button type="button" className="btn btn-ghost" onClick={() => void load(true)} data-testid="work-more">{t("workMore")}</button>}
    </div>
  );
}

export default function WorkPage() {
  return <Suspense fallback={null}><WorkInner /></Suspense>;
}
