"use client";
// The export panel's behaviour: start (one Idempotency-Key per click, kept for retries), poll every 2 s while the job is
// queued or running, attach to a job that is already active, and refresh the project's recent jobs. Rules live in exports.ts.
import { useCallback, useEffect, useReducer, useState } from "react";
import { api, ApiError } from "./api";
import { INITIAL, POLL_MS, activeJob, reduce, startError, type ExportJob } from "./exports";
import { newKey } from "./resolve";

export function useExport(projectId: string) {
  const [ui, dispatch] = useReducer(reduce, INITIAL);
  const [recent, setRecent] = useState<ExportJob[] | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadRecent = useCallback(async (attach: boolean) => {
    try {
      const { jobs } = await api.exportList(projectId, 5);
      setRecent(jobs);
      const act = activeJob(jobs);
      if (attach && act) dispatch({ type: "job", job: act });
    } catch {
      setRecent((r) => r ?? []);
    }
  }, [projectId]);

  useEffect(() => { void loadRecent(true); }, [loadRecent]);

  const jobId = ui.phase === "active" ? ui.job.job_id : null;
  useEffect(() => {
    if (!jobId) return;
    const ctl = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const tick = async () => {
      try {
        const job = await api.exportJob(jobId, ctl.signal);
        if (ctl.signal.aborted) return;
        dispatch({ type: "job", job });
        if (job.status === "queued" || job.status === "running") timer = setTimeout(tick, POLL_MS);
        else void loadRecent(false);
      } catch (e) {
        if (ctl.signal.aborted) return;
        if (e instanceof ApiError && e.status === 404) { dispatch({ type: "reset" }); return; }
        dispatch({ type: "pollFailed" });
        timer = setTimeout(tick, POLL_MS);
      }
    };
    timer = setTimeout(tick, POLL_MS);
    return () => { ctl.abort(); clearTimeout(timer); };
  }, [jobId, loadRecent]);

  /** Click "Export", "Try again" or "Start a new export". A retry after a failed start reuses that click's key. */
  const start = useCallback(async () => {
    const key = ui.phase === "start_failed" ? ui.key : newKey();
    setNotice(null);
    dispatch({ type: "click", newKey: key });
    try {
      dispatch({ type: "started", job: await api.exportStart(projectId, key) });
      void loadRecent(false);
    } catch (e) {
      const se = startError(e);
      if (se.active) {
        try {
          const job = activeJob((await api.exportList(projectId, 5)).jobs);
          if (job) { setNotice(se.message); dispatch({ type: "started", job }); return; }
        } catch { /* fall through to the error */ }
      }
      dispatch({ type: "startFailed", error: { kind: se.kind, message: se.message } });
    }
  }, [ui, projectId, loadRecent]);

  /** A done job's link lasts 15 minutes; reading the job again makes a fresh one. */
  const refreshLink = useCallback(async (id: string) => {
    try {
      const job = await api.exportJob(id);
      if ("job" in ui && ui.job.job_id === id) dispatch({ type: "job", job });
      setRecent((r) => r && r.map((x) => (x.job_id === id ? job : x)));
      return job;
    } catch { return null; }
  }, [ui]);

  return { ui, recent, notice, start, refreshLink };
}
