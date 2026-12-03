"use client";
import { useI18n, type Key } from "@/lib/i18n";
import { LINK_MINUTES, formatBytes, progressPct, type ExportJob } from "@/lib/exports";
import { useExport } from "@/lib/useExport";

function JobStatus({ job, pollErrors }: { job: ExportJob; pollErrors: number }) {
  const { t } = useI18n();
  const pct = progressPct(job);
  return (
    <div className="export-job" data-testid="export-job" data-status={job.status}>
      <p role="status" data-testid="export-status"><b>{t("ex.status.label")}:</b> {t(`ex.status.${job.status}` as Key)}</p>
      {(job.status === "queued" || job.status === "running") && (
        <>
          <div className="meter" role="progressbar" aria-valuemin={0} aria-valuemax={100} aria-valuenow={pct} aria-label={t("ex.status.running")} data-testid="export-bar">
            <span style={{ width: `${pct}%` }} />
          </div>
          <p className="muted small" data-testid="export-numbers">
            {t("ex.progress", { done: (job.buckets_done ?? 0).toLocaleString(), total: (job.buckets_total ?? 0).toLocaleString(), rows: (job.rows ?? 0).toLocaleString() })}
            {" · "}{pct}%
          </p>
        </>
      )}
      {pollErrors > 0 && <p className="muted small" role="status">{t("ex.pollRetry")}</p>}
    </div>
  );
}

function DoneBlock({ job, onNewLink }: { job: ExportJob; onNewLink: () => void }) {
  const { t } = useI18n();
  return (
    <div className="callout ok" data-testid="export-done">
      {job.download_url ? (
        <a className="btn primary" href={job.download_url} download={job.file_name ?? undefined} data-testid="export-link">{t("ex.download")}</a>
      ) : null}
      <p data-testid="export-file">{t("ex.file", { name: job.file_name ?? "export.jsonl", rows: (job.rows ?? 0).toLocaleString(), size: formatBytes(job.bytes ?? 0) })}</p>
      <p className="muted small">{t("ex.linkNote", { n: LINK_MINUTES })}</p>
      <button type="button" className="btn" onClick={onNewLink} data-testid="export-newlink">{t("ex.newLink")}</button>
    </div>
  );
}

export function ExportPanel({ projectId, name }: { projectId: string; name: string }) {
  const { t } = useI18n();
  const { ui, recent, notice, start, refreshLink } = useExport(projectId);
  const current = "job" in ui ? ui.job : null;
  const busy = ui.phase === "starting" || ui.phase === "active";
  const others = (recent ?? []).filter((j) => j.job_id !== current?.job_id);

  return (
    <section className="export-panel" aria-label={t("ex.region", { name })} data-testid={`export-${projectId}`}>
      <h4>{t("ex.title")}</h4>
      <p className="muted small">{t("ex.help")}</p>
      <div className="row">
        {(ui.phase === "idle" || ui.phase === "starting" || ui.phase === "active" || ui.phase === "start_failed") && (
          <button type="button" className="btn primary" disabled={busy} onClick={() => void start()} data-testid="export-start">
            {ui.phase === "starting" ? t("ex.starting") : ui.phase === "start_failed" ? t("ex.retry") : t("ex.button")}
          </button>
        )}
      </div>
      {ui.phase === "start_failed" && (
        <p role="alert" className="callout err" data-testid="export-error">
          {ui.error.kind === "notFound" ? t("ex.notFound") : ui.error.kind === "unavailable" ? t("ex.unavailable") : ui.error.message}
        </p>
      )}
      {notice && <p role="status" className="callout warn" data-testid="export-notice">{t("ex.active", { msg: notice })}</p>}
      {ui.phase === "active" && <JobStatus job={ui.job} pollErrors={ui.pollErrors} />}
      {ui.phase === "done" && (
        <>
          <JobStatus job={ui.job} pollErrors={0} />
          <DoneBlock job={ui.job} onNewLink={() => void refreshLink(ui.job.job_id)} />
          <div className="row"><button type="button" className="btn" onClick={() => void start()} data-testid="export-again">{t("ex.again")}</button></div>
        </>
      )}
      {ui.phase === "failed" && (
        <>
          <JobStatus job={ui.job} pollErrors={0} />
          <p role="alert" className="callout err" data-testid="export-failed">{t("ex.failed", { error: ui.job.error ?? "—" })}</p>
          <div className="row"><button type="button" className="btn primary" onClick={() => void start()} data-testid="export-again">{t("ex.again")}</button></div>
        </>
      )}
      <div className="export-recent" data-testid="export-recent">
        <h5>{t("ex.recent")}</h5>
        {recent === null ? <p className="muted small">{t("ex.recent.loading")}</p> : others.length === 0 ? <p className="muted small">{t("ex.recent.none")}</p> : (
          <ul className="plain">
            {others.map((j) => (
              <li key={j.job_id} data-testid="export-recent-row" data-status={j.status}>
                <span className="badge">{t(`ex.status.${j.status}` as Key)}</span>{" "}
                <span className="small">{t("ex.recent.row", { when: new Date(j.created_at).toLocaleString(), rows: (j.rows ?? 0).toLocaleString(), size: formatBytes(j.bytes ?? 0) })}</span>
                {j.status === "failed" && j.error && <span className="small err-text"> {j.error}</span>}
                {j.status === "done" && (j.download_url
                  ? <> <a href={j.download_url} download={j.file_name ?? undefined}>{t("ex.download")}</a></>
                  : <> <button type="button" className="btn small-btn" onClick={() => void refreshLink(j.job_id)}>{t("ex.getLink")}</button></>)}
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}
