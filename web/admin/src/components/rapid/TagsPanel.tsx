"use client";
// Label content for classify projects (tags or one class): no boxes to draw, so the tags are shown as chips,
// with the ones only one side chose marked (solid / dashed outline, never colour alone).
import { useI18n } from "@/lib/i18n";
import type { DecisionCardData } from "@/lib/rapid/types";
import { sidesOf } from "@/lib/rapid/view";
import { classColor, classLabel, slotKey } from "./names";

export function TagsPanel({ card }: { card: DecisionCardData }) {
  const { t, lang } = useI18n();
  const s = sidesOf(card);
  const rows = [s.first, s.second].filter((x): x is NonNullable<typeof x> => !!x && !x.payload.boxes);
  if (!rows.length) return null;
  const diff = card.comparison?.detail.tags;
  return (
    <div className="rr-tags" data-testid="tags-panel">
      {rows.map((l, idx) => {
        const tags = l.payload.tags ?? (l.payload.cls ? [l.payload.cls] : []);
        const only = new Set(diff ? (idx === 0 ? diff.only_a : diff.only_b) : []);
        return (
          <div key={l.slot} className="rr-tagrow">
            <b>{t(slotKey(card, l.slot))}</b>
            {tags.map((id) => (
              <span key={id} className={`rr-chip-tag ${only.has(id) ? "only" : ""} ${idx === 0 ? "a" : "b"}`}>
                <i style={{ background: classColor(card.project.classes, id) }} aria-hidden />
                {classLabel(card.project.classes, id, lang)}
              </span>
            ))}
          </div>
        );
      })}
    </div>
  );
}
