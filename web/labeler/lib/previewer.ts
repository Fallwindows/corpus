/**
 * The live minor/major badge while a reviewer edits a fix. It never scores anything itself: it asks
 * POST /v1/reviews/{ref}/preview-fix (decisions.md #52), debounced, so the badge and decide(fix) can
 * never disagree. Answers that arrive out of order are dropped; a failed check says so instead of
 * leaving a stale badge on screen.
 */
import type { PreviewFixResult } from "./api";

export type Badge =
  | { state: "idle" }
  | { state: "checking" }
  | { state: "ready"; severity: PreviewFixResult["severity"]; score: number }
  | { state: "error"; code: string };

export class Previewer {
  private seq = 0;
  private timer: ReturnType<typeof setTimeout> | undefined;
  constructor(
    private fetchPreview: (payload: Record<string, unknown>) => Promise<PreviewFixResult>,
    private onChange: (b: Badge) => void,
    private debounceMs = 350,
  ) {}

  /** Ask about this correction (the latest request wins). */
  request(payload: Record<string, unknown>) {
    const id = ++this.seq;
    if (this.timer) clearTimeout(this.timer);
    this.onChange({ state: "checking" });
    this.timer = setTimeout(async () => {
      try {
        const r = await this.fetchPreview(payload);
        if (id === this.seq) this.onChange({ state: "ready", severity: r.severity, score: r.score });
      } catch (e) {
        if (id === this.seq) this.onChange({ state: "error", code: (e as { code?: string })?.code ?? "ERROR" });
      }
    }, this.debounceMs);
  }

  /** Nothing to check (no change yet, or the draft is not complete): drop pending work. */
  idle() {
    this.seq++;
    if (this.timer) clearTimeout(this.timer);
    this.onChange({ state: "idle" });
  }

  dispose() {
    this.seq++;
    if (this.timer) clearTimeout(this.timer);
  }
}
