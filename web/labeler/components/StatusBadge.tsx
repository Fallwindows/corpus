"use client";

import type { WorkStatus } from "@/lib/api";
import type { MsgKey } from "@/lib/i18n";
import { useApp } from "./AppProvider";
import s from "./StatusBadge.module.css";

const KEY: Record<WorkStatus, MsgKey> = {
  approved: "stApproved", in_review: "stInReview", corrected: "stCorrected", rejected: "stRejected",
  gold_pass: "stGoldPass", gold_fail: "stGoldFail",
};

/** Status = icon shape + border style + color: check (approved), clock (in review), pencil (corrected), cross (not accepted). */
export function StatusBadge({ status }: { status: WorkStatus }) {
  const { t } = useApp();
  const p = { width: 14, height: 14, viewBox: "0 0 16 16", fill: "none", stroke: "currentColor", strokeWidth: 2.4, strokeLinecap: "round" as const, strokeLinejoin: "round" as const, "aria-hidden": true };
  const icon = status === "approved" || status === "gold_pass" ? <svg {...p}><path d="M3 8.5l3.2 3.2L13 5" /></svg>
    : status === "in_review" ? <svg {...p}><circle cx="8" cy="8" r="5.2" /><path d="M8 5v3.2l2 1.3" /></svg>
    : status === "corrected" ? <svg {...p}><path d="M3 13l.7-3L10.5 3.2a1.4 1.4 0 0 1 2 0l.3.3a1.4 1.4 0 0 1 0 2L6 12.3z" /></svg>
    : <svg {...p}><path d="M4 4l8 8M12 4l-8 8" /></svg>;
  return (
    <span className={`${s.badge} ${s[status]}`} data-testid="status-badge" data-status={status}>
      <span className={s.ic}>{icon}</span>{t(KEY[status])}
    </span>
  );
}
