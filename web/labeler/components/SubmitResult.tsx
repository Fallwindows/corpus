"use client";

import type { MsgKey } from "@/lib/i18n";
import { useApp } from "./AppProvider";
import s from "./SubmitResult.module.css";

/** The three honest end states of a submit (ui-stage design rules): never a bare toast, never silent. */
export type Result =
  | { state: "sent"; replayed?: boolean }
  | { state: "saved" }
  | { state: "late" }
  | { state: "rejected"; why: MsgKey; detail?: string };

const Icon = ({ state }: { state: Result["state"] }) => (
  <span className={s.icon} aria-hidden="true">
    {state === "sent" ? (
      <svg width="18" height="18" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round"><path d="M3 8.5l3.2 3.2L13 5" /></svg>
    ) : state === "saved" || state === "late" ? (
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round"><rect x="6" y="2" width="12" height="20" rx="2.5" /><path d="M12 7v6M9.5 10.5L12 13l2.5-2.5" /></svg>
    ) : (
      <svg width="18" height="18" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round"><path d="M4 4l8 8M12 4l-8 8" /></svg>
    )}
  </span>
);

export function SubmitResult({ result, onDismiss }: { result: Result; onDismiss: () => void }) {
  const { t } = useApp();
  const title = result.state === "sent" ? (result.replayed ? t("resultReplayed") : t("resultSent"))
    : result.state === "saved" ? t("resultSaved") : result.state === "late" ? t("resultLate") : `${t("resultRejected")}: ${t(result.why)}`;
  const body = result.state === "sent" ? t("resultSentBody") : result.state === "saved" ? t("resultSavedBody") : result.state === "late" ? t("resultLateBody") : null;
  return (
    <div className={`${s.result} ${s[result.state]}`} role={result.state === "rejected" ? "alert" : "status"}
      data-testid="submit-result" data-state={result.state}>
      <Icon state={result.state} />
      <div className={s.text}>
        <strong>{title}</strong>
        {body && <span className={s.body}> {body}</span>}
        {result.state === "rejected" && result.detail && <span className={`${s.detail} mono`}>{result.detail}</span>}
      </div>
      <button type="button" className={s.x} onClick={onDismiss} aria-label={t("dismiss")}>
        <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" /></svg>
      </button>
    </div>
  );
}
