/**
 * Data saver: prefetch the next task and its image only on an unmetered link when the saver is on.
 * The default is on when the browser says the person asked for less data or the link is slow.
 * Everything that touches the browser takes an injected connection so it can be unit tested.
 */
import { lsGet, lsSet } from "./storage";

export interface ConnectionInfo {
  saveData?: boolean;
  effectiveType?: string;
  /** "wifi" | "ethernet" | "cellular" | ... when the browser reports it; often absent */
  type?: string;
}

export const SAVER_KEY = "corpus.dataSaver";

export function connectionNow(): ConnectionInfo | undefined {
  const n = (globalThis as { navigator?: { connection?: ConnectionInfo } }).navigator;
  return n?.connection;
}

/** Default when the person never chose: on for saveData or a 2g-class link, otherwise off. */
export function defaultSaver(c: ConnectionInfo | undefined = connectionNow()): boolean {
  if (!c) return false;
  return c.saveData === true || c.effectiveType === "slow-2g" || c.effectiveType === "2g" || c.effectiveType === "3g";
}

/** The stored choice ("1" / "0"), else the default. */
export function saverOn(stored: string | null = lsGet(SAVER_KEY), c: ConnectionInfo | undefined = connectionNow()): boolean {
  return stored === "1" ? true : stored === "0" ? false : defaultSaver(c);
}

export function setSaver(on: boolean) { lsSet(SAVER_KEY, on ? "1" : "0"); }

/**
 * May we fetch ahead now? Saver off: yes. Saver on: only when the browser says the link is
 * unmetered (wifi / ethernet). A browser that does not report the type counts as "not known to be
 * unmetered", so with the saver on it fetches only what the person is about to look at.
 */
export function prefetchAllowed(saver: boolean, c: ConnectionInfo | undefined = connectionNow()): boolean {
  if (!saver) return true;
  return c?.type === "wifi" || c?.type === "ethernet";
}
