"use client";

import { SKIP_REASONS, type SkipReason } from "@/lib/api";
import type { MsgKey } from "@/lib/i18n";
import { useApp } from "./AppProvider";
import { Chips } from "./Chips";
import { Sheet } from "./Sheet";

const KEY: Record<SkipReason, MsgKey> = {
  cant_see: "skipCantSee", not_sure: "skipNotSure", image_broken: "skipBroken", other: "skipOther",
};

/** Skip is one tap away from done: a row of reason chips, and picking one sends the skip. */
export function SkipSheet({ open, onClose, onPick }: { open: boolean; onClose: () => void; onPick: (r: SkipReason) => void }) {
  const { t } = useApp();
  return (
    <Sheet open={open} onClose={onClose} testId="skip-sheet" title={t("skipWhy")}>
      <p className="muted small" style={{ margin: "0 0 12px" }}>{t("skipBody")}</p>
      <Chips items={SKIP_REASONS.map((id) => ({ id, label: t(KEY[id]) }))} selected={[]} multi={false}
        onToggle={(id) => onPick(id as SkipReason)} testPrefix="skip" stacked />
    </Sheet>
  );
}
