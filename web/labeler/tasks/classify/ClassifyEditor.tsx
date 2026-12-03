"use client";

import { useCallback, useEffect, useRef } from "react";
import { useApp } from "@/components/AppProvider";
import { DockTools } from "@/components/Dock";
import { MediaView } from "@/components/MediaView";
import type { DiffProps, EditorProps, ViewerProps } from "../types";
import { ClassChip } from "../shared/ClassChip";
import { useClasses } from "../shared/useClasses";
import { fromPayload, isMulti, toggleTag, type ClassifyDraft } from "./payload";
import s from "./Classify.module.css";

/** Classification: big tag tiles in the thumb zone, keys 1–9. Single choice or multi-tag per project. */
export function ClassifyEditor({ asset, workerId, project, schemaVersion, draft, onChange, onSubmitShortcut, disabled, onMediaStatus }: EditorProps<ClassifyDraft>) {
  const { t } = useApp();
  const cs = useClasses(project);
  const multi = isMulti(schemaVersion, project.multi_label);
  const draftRef = useRef(draft);
  draftRef.current = draft;

  const pick = useCallback((id: string) => onChange(toggleTag(draftRef.current, id, multi)), [onChange, multi]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (document.querySelector("[data-sheet-open]")) return;
      if (disabled) return;
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key === "Enter") { e.preventDefault(); onSubmitShortcut?.(); return; }
      if (mod || e.altKey) return;
      if (/^[1-9]$/.test(e.key)) {
        const c = cs.list[Number(e.key) - 1];
        if (c) { e.preventDefault(); pick(c.id); }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [disabled, cs, pick, onSubmitShortcut]);

  return (
    <div className={s.editor}>
      <MediaView asset={asset} workerId={workerId} onStatus={onMediaStatus} maxVh={48} />
      <DockTools>
        <fieldset className={s.tags} disabled={disabled}>
          <legend className={s.legend}>
            {multi ? t("pickTags") : t("pickOne")}
            {multi && draft.tags.length > 0 && <span className={s.count} data-testid="tag-count">{t("nChosen", { n: draft.tags.length })}</span>}
          </legend>
          <div className={s.grid} role={multi ? "group" : "radiogroup"} aria-label={multi ? t("pickTags") : t("pickOne")} data-testid="tag-chips">
            {cs.list.map((c, i) => (
              <ClassChip key={c.id} id={c.id} index={i} cs={cs} big multi={multi} active={draft.tags.includes(c.id)}
                onPick={() => pick(c.id)} testId={`tag-${c.id}`} />
            ))}
          </div>
        </fieldset>
      </DockTools>
      <p className={`${s.shortcuts} muted small`}>{t("classifyShortcuts")}</p>
    </div>
  );
}

export function ClassifyViewer({ asset, workerId, project, payload, onMediaStatus }: ViewerProps) {
  const { t } = useApp();
  const cs = useClasses(project);
  const d = fromPayload(payload);
  const chosen = new Set(d?.tags ?? []);
  const others = cs.list.filter((c) => !chosen.has(c.id));
  return (
    <div className={s.editor}>
      <MediaView asset={asset} workerId={workerId} onStatus={onMediaStatus} maxVh={48} />
      {d === null ? <p className="error">{t("noLabel")}</p> : (
        <div className={s.view} data-testid="tag-view">
          <h3 className={s.h3}>{t("chosenTags")}</h3>
          <ul className={s.chosen}>
            {[...chosen].map((id) => (
              <li key={id} className={s.chosenTag} data-testid={`chosen-${id}`}>
                <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round"><path d="M3 8.5l3.2 3.2L13 5" /></svg>
                <span className={s.swatch} style={{ background: cs.color(id) }} aria-hidden="true" />
                {cs.label(id)}
              </li>
            ))}
          </ul>
          {others.length > 0 && (
            <p className="muted small">{t("notChosen")}: {others.map((c) => cs.label(c.id)).join(", ")}</p>
          )}
        </div>
      )}
    </div>
  );
}

/** Tags before and after a correction: kept, removed (struck through, minus) and added (plus). */
export function ClassifyDiff({ asset, workerId, project, before, after, view }: DiffProps) {
  const { t } = useApp();
  const cs = useClasses(project);
  const b = fromPayload(before)?.tags ?? [];
  const a = fromPayload(after)?.tags ?? null;
  const v = a === null ? "yours" : view;
  const items: { id: string; kind: "kept" | "removed" | "added" }[] =
    v === "yours" ? b.map((id) => ({ id, kind: "kept" as const }))
    : v === "corrected" ? (a ?? []).map((id) => ({ id, kind: "kept" as const }))
    : [
        ...b.filter((id) => (a ?? []).includes(id)).map((id) => ({ id, kind: "kept" as const })),
        ...b.filter((id) => !(a ?? []).includes(id)).map((id) => ({ id, kind: "removed" as const })),
        ...(a ?? []).filter((id) => !b.includes(id)).map((id) => ({ id, kind: "added" as const })),
      ];
  const mark = { kept: "✓", removed: "−", added: "+" } as const;
  return (
    <div className={s.editor} data-testid="tag-diff" data-view={v}>
      <MediaView asset={asset} workerId={workerId} maxVh={48} />
      <ul className={s.chosen}>
        {items.map(({ id, kind }) => (
          <li key={`${kind}-${id}`} className={`${s.chosenTag} ${kind === "removed" ? s.dDel : kind === "added" ? s.dAdd : ""}`} data-testid={`diff-${kind}-${id}`}>
            <span aria-hidden="true" className={s.dMark}>{mark[kind]}</span>
            <span className={s.swatch} style={{ background: cs.color(id) }} aria-hidden="true" />
            {cs.label(id)}
            {v === "both" && <span className="small">({kind === "kept" ? t("tagKept") : kind === "removed" ? t("tagRemoved") : t("tagAdded")})</span>}
          </li>
        ))}
        {items.length === 0 && <li className="muted">{t("noBoxes")}</li>}
      </ul>
    </div>
  );
}
