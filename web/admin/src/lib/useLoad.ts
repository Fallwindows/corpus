"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError } from "./api";

export interface LoadState<T> {
  data: T | undefined;
  error: ApiError | undefined;
  loading: boolean;
  updatedAt: number | undefined;
  reload: () => void;
}

/** Fetch on mount and on reload(); aborts stale requests. `fn` must be stable (useCallback). */
export function useLoad<T>(fn: (signal: AbortSignal) => Promise<T>): LoadState<T> {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<ApiError>();
  const [loading, setLoading] = useState(true);
  const [updatedAt, setUpdatedAt] = useState<number>();
  const [tick, setTick] = useState(0);
  const ctl = useRef<AbortController | null>(null);

  useEffect(() => {
    ctl.current?.abort();
    const c = new AbortController();
    ctl.current = c;
    setLoading(true);
    fn(c.signal).then(
      (d) => {
        if (c.signal.aborted) return;
        setData(d);
        setError(undefined);
        setUpdatedAt(Date.now());
        setLoading(false);
      },
      (e: unknown) => {
        if (c.signal.aborted) return;
        setError(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e)));
        setLoading(false);
      },
    );
    return () => c.abort();
  }, [fn, tick]);

  const reload = useCallback(() => setTick((n) => n + 1), []);
  return { data, error, loading, updatedAt, reload };
}
