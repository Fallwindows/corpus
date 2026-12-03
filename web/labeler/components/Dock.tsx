"use client";

import { createContext, useContext, type ReactNode } from "react";
import { createPortal } from "react-dom";

/**
 * The thumb-zone dock: TaskRunner owns a slot just above Skip/Submit (sticky at the bottom on phones,
 * in the side column on desktop). Editors put their tool switcher (class chips, tags) there with
 * <DockTools>, so the controls used on every task sit where the thumb already is. Without a dock
 * (e.g. a page that renders an editor on its own) the tools render inline.
 */
const DockCtx = createContext<HTMLElement | null>(null);

export function DockProvider({ el, children }: { el: HTMLElement | null; children: ReactNode }) {
  return <DockCtx.Provider value={el}>{children}</DockCtx.Provider>;
}

export function DockTools({ children }: { children: ReactNode }) {
  const el = useContext(DockCtx);
  return el ? createPortal(children, el) : <>{children}</>;
}
