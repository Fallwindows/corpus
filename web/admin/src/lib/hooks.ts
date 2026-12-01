"use client";
import { useCallback } from "react";
import { api, DISPUTES_LIMIT } from "./api";
import { useLoad } from "./useLoad";
import { oldestFirst } from "./util";

export function useDisputes() {
  const fn = useCallback(async (s: AbortSignal) => oldestFirst(await api.disputes(DISPUTES_LIMIT, s)), []);
  const st = useLoad(fn);
  return { ...st, truncated: (st.data?.length ?? 0) >= DISPUTES_LIMIT };
}

export function useRouting() {
  const fn = useCallback((s: AbortSignal) => api.routing(s), []);
  return useLoad(fn);
}
