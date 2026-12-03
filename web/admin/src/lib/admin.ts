"use client";
import { useEffect, useState } from "react";
import { setAdminId } from "./api";

export interface AdminSession { username: string; worker_id: string }

/** The signed-in admin from the session cookie (demo and local modes). null while loading or when the app has no sign-in. */
export function useAdminSession(): { admin: AdminSession | null; ready: boolean } {
  const [admin, setAdmin] = useState<AdminSession | null>(null);
  const [ready, setReady] = useState(false);
  useEffect(() => {
    let live = true;
    fetch("/api/demo/me", { cache: "no-store" })
      .then((r) => (r.ok ? (r.json() as Promise<AdminSession>) : null))
      .catch(() => null)
      .then((a) => {
        if (!live) return;
        if (a?.worker_id) setAdminId(a.worker_id);
        setAdmin(a);
        setReady(true);
      });
    return () => { live = false; };
  }, []);
  return { admin, ready };
}
