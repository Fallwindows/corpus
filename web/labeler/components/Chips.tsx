"use client";

import s from "./Chips.module.css";

export interface ChipItem { id: string; label: string }

/**
 * Big, thumb-sized choice chips with a check mark (shape) as well as a colour change. One tap picks
 * (single) or toggles (multi). Used by the skip reason and the reject reason; no free text here.
 */
export function Chips({ items, selected, onToggle, testPrefix, stacked, multi = true, label }: {
  items: ChipItem[]; selected: string[]; onToggle: (id: string) => void; testPrefix: string;
  stacked?: boolean; multi?: boolean; label?: string;
}) {
  return (
    <>
      {label && <p className={s.label}>{label}</p>}
      <ul className={`${s.row} ${stacked ? s.stack : ""}`} role={multi ? "group" : "radiogroup"} aria-label={label}>
        {items.map((c) => {
          const on = selected.includes(c.id);
          return (
            <li key={c.id}>
              <button type="button" role={multi ? "checkbox" : "radio"} aria-checked={on} className={`${s.chip} ${on ? s.on : ""}`}
                onClick={() => onToggle(c.id)} data-testid={`${testPrefix}-${c.id}`}>
                <span className={s.mark} aria-hidden="true">
                  {on && <svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round"><path d="M3 8.5l3.2 3.2L13 5" /></svg>}
                </span>
                {c.label}
              </button>
            </li>
          );
        })}
      </ul>
    </>
  );
}
export { s as chipStyles };
