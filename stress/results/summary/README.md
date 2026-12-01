# Stress/breaker results summary (2026-11-30)

Built from existing run outputs under `stress/results/`. No load, seeder, docker, kubectl or pytest was run.
Only files in this directory were written. The build script lives in the agent scratchpad and is not kept here.

## Gap that matters most: the SSD figure conflicts

- **Brief (not in any repo file):** "diskguard status later read 3.279 TB device-wide, with ~0.77 TB written by non-Corpus processes while Corpus was frozen."
- **File:** `stress/results/BREAKER_PROGRESS.md` line 178 records `stress.diskguard status` = **3.276 TB** since baseline. Line 179 says +772 GB were written device-wide while no breaker process ran. Lines 180-182 say this is **not attributable** from the breaker side (other agents' work, fixer worktrees, a pytest run were possible causes).
- No repo file contains 3.279. The brief's wording "written by non-Corpus processes" is stronger than the log, which does not attribute the writes.
- Both readings are kept in `headline.json` (`SSD_ledger`) and in the last row of `ssd.csv`. The ledger's last line is 2.503 TB (`disk_ledger.csv` line 1556), and there are no later ledger lines.

## Files

- `headline.json`: one object per experiment (A first run, A post-fix re-run, B final, C, D, E, F, G, SSD ledger, findings pointer).
  Every number is `{"value", "source", ...}`. `source` names a file plus a JSON key, a CSV line, or a line of `BREAKER_PROGRESS.md` / `handoff/breaker.md`.
  Line numbers for narrative citations are resolved by searching for the quoted snippet, so each cited line really contains it.
  Arithmetic is shown in `derivation`. Values that exist only in the narrative are labelled as such.
- `b_timeseries.csv`: per-second data for B final run `B/20261130T170252Z`, from `b_chart.csv` (1,567 rows).
  Columns: `t_s, stage, users, acks_per_s, p99_ms, errors_per_s, api_pods, shards`, plus `api_pods_desired, buckets_per_shard, migrations_in_flight, req_per_s, p50_ms, loadavg_1m`. No requested column was missing. `p99_ms` is blank when there were no requests that second.
- `a_ramp.csv`: per-second users, acks/s and p99 for the two A ramps (`A/20261130T154512Z` first run, `A/20261130T192749Z` re-run), from each run's `timeseries.csv`. Pre-run rows are dropped; the STOP steps are kept.
- `e_chaos.csv`: 13 executed faults (E1: 9 rows, E2: 4 rows; `chaos_events.jsonl`, `recovery.json`) plus one aggregate row for the E3 mover-kill churn (104 SIGKILLs). The E1 `api_pods` injection that failed to run is not in the CSV; see gaps.
- `ssd.csv`: `disk_ledger.csv` downsampled to the first sample in each UTC minute (279 minute rows plus the final ledger line), with phase, cumulative bytes, decimal TB (bytes / 1e12) and free bytes. The last row is the final ledger line with the brief's statement and the file's statement.
- `findings.csv`: findings 300-307 with severity (from the finding file headers and the handoff table) and the status given in the brief. `status_basis` names the file that was checked.

## Gaps and ambiguities

1. **SSD conflict** (see the section above).
2. **B run length.** `b_summary.json` and `b_chart.csv` give 1,567 s. The narrative says 1,556 s (`BREAKER_PROGRESS.md` line 79). Both are kept.
3. **Hold durations.** Narrative: A hold 297 s, F/175718Z 600 s. `summary.json` `seconds`: 307 and 607. Headline uses the narrative; the summary values are notes.
4. **Narrative vs recomputed stage means (cross-check only, not used as headline).** Stage means from the `timeseries.csv` rows agree with the narrative within about 1 acks/s for the A re-run ramp (194.1, 245.8, 289.0, 310.1, 322.6, 329.7) and the two holds (A hold 213.1 over 300 rows vs narrative 214; A re-run hold 222.4 vs narrative 223.6). The gap is the window definition. The A first-run ramp stage means (199.5, 241.3, 263.3) match the narrative's "≈200" and "≈240".
5. **Approximate first-run ramp values.** The A first-run ramp numbers (≈200, ≈240, p99 ≈100 ms) exist only as narrative approximations (`BREAKER_PROGRESS.md` line 26). They are labelled "narrative approximation" in `headline.json`.
6. **Checker outputs.** The A first-run checker claim (0 violations over 191,924 acks, line 37) has no output file in this set: `epoch-A/check/` holds acks files only. The A re-run checker output is `epoch-C/check-base/check.json` (only 3 seed I9 flags on seeded projects; the stress project was clean per line 156). The E1 first-pass checker had 2 I8 false positives while ladder lag > 0; `check2.json` (ok) is the one cited.
7. **E errors are per window, not additive.** `recovery.json` `errors` are client-window counts and the windows overlap, so they do not sum to the "5,006 unexpected errors" in line 90. E1's `api_pods` row (`errors_during` 268) belongs to a fault that did not run ("no ready API pods to delete"); its window may include other faults' errors. "acks lost = 0" is a whole-run checker result, not per-fault attribution. E3 has no per-kill timestamps or recovery values (`move_churn.json` has none).
8. **E counts.** 14 scheduled, 13 executed (9 in E1 + 4 in E2), line 99. The E1 failed injection is in `chaos_events.jsonl` line 3 and is counted in `chaos_summary.json` `injected: 10`. The E3 104 SIGKILLs are separate from the 14.
9. **G rates.** `ingest.json` gives steady rates of 40.84, 51.97 and 52.6 files/s. The narrative rounds to 40.8, 52.0 and 52.6. Wall-clock totals are 39.15, 49.1 and 49.68. Run `G/20261130T181030Z` failed (asyncpg DataError in `.out`) and has no result. The 10 TB/day projection (`handoff/breaker.md` lines 76-78) is an assumption, not a measurement.
10. **C not measured.** Per step 8b (`BREAKER_PROGRESS.md` lines 167-177) the 20M seed stopped at the soft cap and was not resumed. The C load run, split attempt and snapshot were not run. The partial-seed numbers in `headline.json` are context only.
11. **A host-API diagnostic (~350 acks/s, line 39)** has no run directory in this set. It is cited from the narrative only.
12. **Findings statuses.** Statuses are the ones given in the brief. The fix handoffs (`handoff/fix-303.md`, `fix-304-305.md`, `fix-306.md`, `fix-307.md`) describe the changes and their unit tests, and they do not record whether the change is merged; "merged" comes from the brief only. Finding 304/305 notes say validation is by unit tests only. For 302: `deploy/api.Dockerfile` line 12 now ends with a backslash (checked on disk), so the fix is present. `handoff/breaker.md` lines 85 and 107 predate that and still list 302 as blocking. The image was built from a scratch copy with the same one-character fix (`BREAKER_PROGRESS.md` line 74); a build from main was not re-run here.
13. **Hold request p99 and per-second max.** The narrative's request p99 (150 ms for A, 120 ms for the re-run) comes from the narrative. `summary.json` `max_p99_ms` is the largest per-second value (1,071.69 for A, 185.04 for the re-run).
14. **Not read, by instruction:** `acks.jsonl`, `metrics.json`, `request_bins/`, the sidecar CSVs and other large files. Nothing in this summary comes from them.
15. **Units.** The ledger's TB is decimal (2,503,292,575,744 B = 2.503 TB), which matches the narrative's 2.503.
16. `stress/results/DISKGUARD_PAUSED` is still present (soft-cap pause, `reason: soft`, `action: ASK THE USER`). Nothing here clears it.
