"use client";

import { useMemo, useState } from "react";
import type { AssetView, ProjectBrief } from "@/lib/api";
import { findTaskUI } from "@/tasks/registry";
import type { DiffView } from "@/tasks/types";
import { useApp } from "./AppProvider";
import s from "./LabelDiff.module.css";

export interface DiffSource {
  asset: AssetView; project: ProjectBrief; schema_id: string; schema_version: number;
  payload?: Record<string, unknown> | null; corrected_payload?: Record<string, unknown> | null;
}

/**
 * The before/after of one label, in the same viewer the reviewer uses: boxes are drawn on the picture
 * (yours dashed gray, corrected in color), tags as kept / removed / added chips. Without a correction it
 * simply shows the label. Never receives a gold answer: gold items carry no payload.
 */
export function LabelDiff({ src, workerId, startView = "both" }: { src: DiffSource; workerId: string; startView?: DiffView }) {
  const { t } = useApp();
  const ui = useMemo(() => findTaskUI(src.schema_id, src.schema_version), [src.schema_id, src.schema_version]);
  const hasAfter = !!src.corrected_payload;
  const [view, setView] = useState<DiffView>(hasAfter ? startView : "yours");
  if (!ui) return null;
  const ctx = { asset: src.asset, project: src.project, schemaVersion: src.schema_version };
  const views: [DiffView, string][] = [["yours", t("baYours")], ["corrected", t("baCorrected")], ["both", t("baBoth")]];
  return (
    <div className={s.wrap} data-testid="label-diff">
      {hasAfter && (
        <div className={s.seg} role="radiogroup" aria-label={t("baBoth")}>
          {views.map(([v, label]) => (
            <button key={v} type="button" role="radio" aria-checked={view === v} onClick={() => setView(v)} data-testid={`diff-view-${v}`}>{label}</button>
          ))}
        </div>
      )}
      {ui.Diff ? <ui.Diff {...ctx} workerId={workerId} before={src.payload ?? null} after={src.corrected_payload ?? null} view={hasAfter ? view : "yours"} />
        : <ui.Viewer {...ctx} workerId={workerId} payload={src.payload ?? null} />}
    </div>
  );
}
