"use client";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useRef, useState } from "react";
import { ErrorBox, KindBadge, Loading, NotAvailable, PageHead } from "@/components/bits";
import { api } from "@/lib/api";
import { useDisputes } from "@/lib/hooks";
import { useI18n } from "@/lib/i18n";
import { MAX_ATTEMPTS, createResolveAction, runResolve, type ResolveAction, type ResolveOutcome } from "@/lib/resolve";
import { formatAge } from "@/lib/util";

type Phase =
  | { p: "idle" }
  | { p: "confirm"; resolution: "approve" | "reject" }
  | { p: "sending"; retry?: { n: number; ms: number } }
  | { p: "done"; outcome: ResolveOutcome };

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

export default function DisputeDetail() {
  const { t } = useI18n();
  const params = useParams<{ ref: string }>();
  const ref = decodeURIComponent(params.ref);
  const { data, error, loading, reload } = useDisputes();
  const [note, setNote] = useState("");
  const [phase, setPhase] = useState<Phase>({ p: "idle" });
  // The action (and its Idempotency-Key) is created once per confirmed click and kept here, so a
  // "Try again" after a 503 re-sends the very same key. A new decision creates a new action.
  const action = useRef<ResolveAction | null>(null);

  const dispute = data?.find((d) => d.dispute_ref === ref);

  async function send(a: ResolveAction) {
    setPhase({ p: "sending" });
    const outcome = await runResolve(a, {
      send: (x) => api.resolve(x.ref, x.resolution, x.note, x.key),
      sleep,
      onRetry: (n, ms) => setPhase({ p: "sending", retry: { n, ms } }),
    });
    setPhase({ p: "done", outcome });
    if (outcome.kind === "ok" || outcome.kind === "already_resolved") reload();
  }

  function confirm(resolution: "approve" | "reject") {
    action.current = createResolveAction(ref, resolution, note);
    void send(action.current);
  }

  const busy = phase.p === "sending";
  const outcome = phase.p === "done" ? phase.outcome : undefined;
  const resolved = outcome?.kind === "ok" || outcome?.kind === "already_resolved";

  return (
    <>
      <p className="back">
        <Link href="/disputes">← {t("detail.backToQueue")}</Link>
      </p>
      <PageHead title={t("detail.title")}>
        <span className="mono">{ref}</span>
      </PageHead>

      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Loading />}

      {outcome?.kind === "ok" && (
        <div role="status" className="callout ok" data-testid="resolved">
          {t(outcome.replayed ? "detail.resolvedReplay" : "detail.resolved", { state: outcome.result.task_state })}{" "}
          <Link href="/disputes">{t("detail.backToQueue")}</Link>
        </div>
      )}
      {outcome?.kind === "already_resolved" && (
        <div role="alert" className="callout warn">
          {t("detail.alreadyResolved")} <Link href="/disputes">{t("detail.backToQueue")}</Link>
        </div>
      )}

      {data && !dispute && !resolved && <div className="callout warn" role="note">{t("detail.notFound")}</div>}

      {dispute && (
        <>
          <dl className="facts">
            <div><dt>{t("col.kind")}</dt><dd><KindBadge kind={dispute.kind} /></dd></div>
            <div><dt>{t("col.age")}</dt><dd>{formatAge(dispute.created_at)} <span className="muted small">({new Date(dispute.created_at).toLocaleString()})</span></dd></div>
            <div><dt>{t("detail.state")}</dt><dd>{dispute.state}</dd></div>
            <div><dt>{t("detail.task")}</dt><dd className="mono">{dispute.task_ref}</dd></div>
            <div><dt>{t("detail.assetId")}</dt><dd className="mono">{dispute.asset_id}</dd></div>
            <div>
              <dt>{t("col.labeler")}</dt>
              <dd>
                {dispute.labeler_id ? (
                  <Link href={`/workers/${dispute.labeler_id}`} className="mono">{dispute.labeler_id}</Link>
                ) : "—"}
              </dd>
            </div>
          </dl>

          <div className="side-by-side">
            <section aria-labelledby="h-asset" className="card">
              <h2 id="h-asset">{t("detail.asset")}</h2>
              <NotAvailable>{t("detail.assetNA")}</NotAvailable>
            </section>
            <section aria-labelledby="h-labels" className="card">
              <h2 id="h-labels">{t("detail.labels")}</h2>
              <NotAvailable>{t("detail.labelsNA")}</NotAvailable>
            </section>
          </div>

          {!resolved && (
            <section aria-labelledby="h-decision" className="card">
              <h2 id="h-decision">{t("detail.decision")}</h2>
              <label htmlFor="note">{t("detail.note")}</label>
              <textarea
                id="note"
                rows={3}
                maxLength={4000}
                value={note}
                disabled={busy || phase.p === "done"}
                onChange={(e) => setNote(e.target.value)}
              />

              {phase.p === "idle" && (
                <div className="row">
                  <button type="button" className="btn ok" onClick={() => setPhase({ p: "confirm", resolution: "approve" })}>
                    {t("detail.approve")}
                  </button>
                  <button type="button" className="btn danger" onClick={() => setPhase({ p: "confirm", resolution: "reject" })}>
                    {t("detail.reject")}
                  </button>
                </div>
              )}

              {phase.p === "confirm" && (
                <div className="confirm" role="group" aria-label={t("detail.decision")}>
                  <p>{t(phase.resolution === "approve" ? "detail.approveHelp" : "detail.rejectHelp")}</p>
                  <div className="row">
                    <button
                      type="button"
                      autoFocus
                      className={`btn ${phase.resolution === "approve" ? "ok" : "danger"}`}
                      onClick={() => confirm(phase.resolution)}
                    >
                      {t("detail.confirm", { what: t(phase.resolution === "approve" ? "detail.approve" : "detail.reject") })}
                    </button>
                    <button type="button" className="btn" onClick={() => setPhase({ p: "idle" })}>
                      {t("detail.cancel")}
                    </button>
                  </div>
                </div>
              )}

              {phase.p === "sending" && (
                <p role="status" className="muted">
                  {phase.retry
                    ? t("detail.retrying", { n: phase.retry.n + 1, max: MAX_ATTEMPTS, s: Math.ceil(phase.retry.ms / 1000) })
                    : t("detail.sending")}
                </p>
              )}

              {outcome?.kind === "unavailable" && action.current && (
                <div role="alert" className="callout err">
                  <div>{t("detail.unavailable")}</div>
                  <div className="row">
                    <button type="button" className="btn" onClick={() => void send(action.current!)}>
                      {t("detail.tryAgain")}
                    </button>
                  </div>
                </div>
              )}
              {outcome?.kind === "conflict" && <div role="alert" className="callout err">{t("detail.conflict")}</div>}
              {outcome?.kind === "error" && (
                <div role="alert" className="callout err">
                  {outcome.message} <code>{outcome.status} {outcome.code}</code>
                </div>
              )}
            </section>
          )}
        </>
      )}
    </>
  );
}
