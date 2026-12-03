"use client";
import { useEffect, useMemo, useRef, useState } from "react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { StatusBadge } from "@/components/bits";
import { api, ApiError } from "@/lib/api";
import { useI18n } from "@/lib/i18n";
import { consequenceKey, makeKeyHolder, mapWorkerError, type MappedWorkerError, type WorkerAction, type WorkerActionResult, type WorkerDetail } from "@/lib/workers";

/**
 * Confirm dialog for one status action. It reads the worker itself (so it always has the current status and
 * status_version), spells out the consequence, requires a note, and sends expected_status_version. The
 * Idempotency-Key is made once per (action, version, note) and reused on every retry; a 409 offers a refresh.
 */
export function WorkerActionDialog({
  workerId, action, onClose, onDone,
}: { workerId: string; action: WorkerAction | null; onClose: () => void; onDone: (r: WorkerActionResult) => void }) {
  const { t } = useI18n();
  const [w, setW] = useState<WorkerDetail | null>(null);
  const [loadErr, setLoadErr] = useState<ApiError | null>(null);
  const [note, setNote] = useState("");
  const [clearFlag, setClearFlag] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<MappedWorkerError | null>(null);
  const [tick, setTick] = useState(0);
  const keys = useRef(makeKeyHolder());

  useEffect(() => {
    if (!action) return;
    const c = new AbortController();
    setW(null); setLoadErr(null); setErr(null); setNote(""); setClearFlag(false);
    api.workerDetail(workerId, c.signal).then(setW, (e) => { if (!c.signal.aborted) setLoadErr(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e))); });
    return () => c.abort();
  }, [action, workerId, tick]);

  const label = action ? t(`wd.action.${action}` as never) : "";
  const noteOk = note.trim().length > 0;
  const notAllowed = !!(w && action && !w.allowed_actions.includes(action));
  const body = useMemo(
    () => (w && action ? { action, expected_status_version: w.status_version, note: note.trim(), ...(clearFlag ? { clear_flag: true } : {}) } : null),
    [w, action, note, clearFlag],
  );

  async function go() {
    if (!body || !noteOk) return;
    setBusy(true); setErr(null);
    try {
      const r = await api.workerAction(workerId, body, keys.current(JSON.stringify([workerId, body])));
      onDone(r);
    } catch (e) {
      setErr(mapWorkerError(e instanceof ApiError ? e : new ApiError(0, "NETWORK", String(e))));
    } finally {
      setBusy(false);
    }
  }

  return (
    <ConfirmDialog
      open={!!action} testId="worker-action" danger={action === "cut_off"} busy={busy}
      title={t("wa.title", { action: label, name: w?.display_name ?? "…" })}
      confirmLabel={err?.kind === "unavailable" ? t("wa.tryAgain") : t("wa.confirm", { action: label })}
      confirmDisabled={!w || !noteOk || notAllowed || err?.kind === "conflict"}
      onConfirm={() => void go()} onCancel={onClose}
    >
      {loadErr && <p role="alert" className="err-text">{loadErr.message}</p>}
      {!w && !loadErr && <p className="muted" role="status">{t("wa.loading")}</p>}
      {w && action && (
        <>
          <p>{t("wa.status")}: <StatusBadge status={w.status} />{w.flagged && <span className="flag"> ⚑ {t("wl.flag")}</span>} <span className="muted small">v{w.status_version}</span></p>
          {notAllowed && <p role="alert" className="callout warn" data-testid="not-allowed">{t("wa.notAllowed", { action: label, status: t(`status.${w.status}` as never) })}</p>}
          <p data-testid="consequence"><b>{t(consequenceKey(action, w.status) as never)}</b></p>
          {action === "reinstate" && w.status === "flagged" && (
            <label className="chk"><input type="checkbox" checked={clearFlag} onChange={(e) => setClearFlag(e.target.checked)} /> {t("wa.clearFlag")}</label>
          )}
          <label className="fld">
            <span>{t("wa.note")}</span>
            <textarea rows={3} value={note} maxLength={2000} onChange={(e) => setNote(e.target.value)} data-testid="action-note" aria-invalid={!noteOk && note.length > 0} />
          </label>
          {!noteOk && <p className="muted small">{t("wa.noteRequired")}</p>}
          <p className="muted small">{t("wa.undoable")}</p>
        </>
      )}
      {err && (
        <div role="alert" className="callout err" data-testid="action-error">
          {t(err.key as never, err.vars)}
          {err.kind === "conflict" && <div><button type="button" className="btn" onClick={() => setTick((n) => n + 1)} data-testid="action-refresh">{t("wa.refresh")}</button></div>}
        </div>
      )}
    </ConfirmDialog>
  );
}
