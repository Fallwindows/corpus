"use client";
import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError, type WorkerStatusView } from "./api";
import { useDisputes } from "./hooks";
import { loadManualWorkers, saveManualWorkers, UUID_RE } from "./util";

export interface WorkerRow {
  id: string;
  source: "dispute" | "manual";
  worker?: WorkerStatusView;
  error?: ApiError;
}

const MAX_WORKERS = 200;

/**
 * API v0 cannot list workers. The known set = labelers seen on open disputes + ids the admin added.
 * Each is read with GET /v1/workers/me acting as that worker.
 */
export function useKnownWorkers() {
  const disputes = useDisputes();
  const [manual, setManual] = useState<string[]>([]);
  const [rows, setRows] = useState<WorkerRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);

  useEffect(() => setManual(loadManualWorkers()), []);

  const ids = useMemo(() => {
    const m = new Map<string, "dispute" | "manual">();
    for (const d of disputes.data ?? []) if (d.labeler_id) m.set(d.labeler_id, "dispute");
    for (const id of manual) if (!m.has(id)) m.set(id, "manual");
    return [...m.entries()].slice(0, MAX_WORKERS);
  }, [disputes.data, manual]);

  const key = ids.map(([i]) => i).join(",");
  useEffect(() => {
    if (disputes.loading && !disputes.data) return;
    const c = new AbortController();
    setLoading(true);
    Promise.all(
      ids.map(async ([id, source]): Promise<WorkerRow> => {
        try {
          return { id, source, worker: await api.worker(id, c.signal) };
        } catch (e) {
          return { id, source, error: e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e)) };
        }
      }),
    ).then((r) => {
      if (c.signal.aborted) return;
      setRows(r);
      setLoading(false);
    });
    return () => c.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, tick, disputes.loading]);

  const add = useCallback((id: string): boolean => {
    const v = id.trim().toLowerCase();
    if (!UUID_RE.test(v)) return false;
    setManual((cur) => {
      const next = cur.includes(v) ? cur : [...cur, v];
      saveManualWorkers(next);
      return next;
    });
    return true;
  }, []);

  const remove = useCallback((id: string) => {
    setManual((cur) => {
      const next = cur.filter((x) => x !== id);
      saveManualWorkers(next);
      return next;
    });
  }, []);

  const reload = useCallback(() => {
    disputes.reload();
    setTick((n) => n + 1);
  }, [disputes]);

  return { rows, loading: loading || disputes.loading, disputesError: disputes.error, reload, add, remove };
}
