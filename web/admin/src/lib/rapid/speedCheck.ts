// Speed check (docs/plans/ui-stage.md, "Keeping fast decisions honest"): 10 decisions in a row, each under
// 1.5 s, trigger a one-time nudge. The nudge is logged, never blocking.

export const SPEED_RUN = 10;
export const SPEED_FAST_MS = 1500;

export class SpeedCheck {
  private streak = 0;
  private fired = false;

  constructor(private readonly run = SPEED_RUN, private readonly fastMs = SPEED_FAST_MS) {}

  /** Record one decision's time. Returns true exactly once, on the decision that completes the run. */
  record(decisionMs: number): boolean {
    if (decisionMs < this.fastMs) this.streak += 1;
    else this.streak = 0;
    if (!this.fired && this.streak >= this.run) {
      this.fired = true;
      return true;
    }
    return false;
  }

  /** An undo takes the decision back out of the run. */
  reset(): void {
    this.streak = 0;
  }

  get current(): number {
    return this.streak;
  }
}
