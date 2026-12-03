"use client";

import type { ClassSet } from "@/lib/classes";
import s from "./ClassChip.module.css";

/**
 * One class choice: color swatch + (when the project has one) a small example crop + the name +
 * the 1–9 key. Selection is shown by a check mark and a thicker outline, never by color alone.
 */
export function ClassChip({ id, index, cs, active, multi, big, onPick, disabled, testId }: {
  id: string; index: number; cs: ClassSet; active: boolean; multi?: boolean; big?: boolean;
  onPick: () => void; disabled?: boolean; testId: string;
}) {
  const ex = cs.example(id);
  const mark = (
    <span className={s.mark} aria-hidden="true">
      {active ? (
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round"><path d="M3 8.5l3.2 3.2L13 5" /></svg>
      ) : null}
    </span>
  );
  return (
    <button type="button" role={multi ? "checkbox" : "radio"} aria-checked={active} disabled={disabled}
      className={`${s.chip} ${big ? s.big : ""} ${active ? s.on : ""}`} onClick={onPick} data-testid={testId}>
      {big ? (
        // Big tile: the picture (or a color block) carries the check mark; the name gets the room.
        <span className={s.pic} style={{ borderColor: cs.color(id), background: ex ? undefined : cs.color(id) }}>
          {/* eslint-disable-next-line @next/next/no-img-element -- presigned example crop */}
          {ex ? <img src={ex} alt="" draggable={false} referrerPolicy="no-referrer" /> : null}
          {mark}
        </span>
      ) : (
        <>
          {mark}
          {/* eslint-disable-next-line @next/next/no-img-element -- presigned example crop */}
          {ex ? <img className={s.example} src={ex} alt="" draggable={false} referrerPolicy="no-referrer" style={{ borderColor: cs.color(id) }} /> : null}
        </>
      )}
      <span className={s.swatch} style={{ background: cs.color(id) }} aria-hidden="true" />
      <span className={s.name}>{cs.label(id)}</span>
      {index < 9 && <kbd className={s.kbd} aria-hidden="true">{index + 1}</kbd>}
    </button>
  );
}
