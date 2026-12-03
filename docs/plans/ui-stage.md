# Corpus UI stage: fast dispute resolution and UX upgrades

Dec 2, 2026

## How to use this prompt

Give this whole doc to the orchestrating agent as an **amendment to the UI stage plan**. Where the two disagree, this doc wins. Everything in the plan that this doc does not touch stays as written.

**Your job, agent:** build the UI stage as planned, plus a fast admin queue ("Rapid Resolve") for working through disputes in bulk, plus the design upgrades and corrections below. Read the plan (summarised in the section below), `SYSTEM_OVERVIEW.md`, `docs/contracts/` and `docs/decisions.md` first. Record every ruling you make in `docs/decisions.md`, the same way as the existing 41 entries.

The rules that still hold:

- Contracts first: schema in `docs/contracts/schema.sql`, routes in `openapi.yaml`, events in `events.json`, and every new route in `corpus/api/fakes.py` and both web fake APIs.
- Every change keeps the 12 invariants green. A new rule that the invariant checker should enforce gets a checker clause and a seeded-violation self-test.
- Agents are Sonnet. Docker stays capped at 8 cores. Follow `docs/contracts/coexistence.md` (ports, labels, no global prune). Stay clear of the other agent on this machine.
- The labelers are farmers, ranchers, growers and students in the US, Mexico and Colombia, mostly on phones and often on poor connections. Design for them first. Admins are a small team at desks.

## Layered quality control (the model this stage follows)

Work is done, then reviewed, then the reviews themselves are audited, with feedback flowing back down at each layer. Corpus already has the first two layers; this stage adds the third and makes each layer fast.

| Practice | What it means for Corpus |
| --- | --- |
| Workforce quality is the biggest lever on data quality | Make worker quality visible everywhere an admin decides something: agreement rate, recent fails, status, next to every dispute. |
| A separate auditor layer checks whether reviewers' failures were fair, and gives reviewers feedback | Admin decisions on `review_rejected` and major-fix disputes also grade the **reviewer**. Track a per-reviewer "upheld rate" and show reviewers their overturned calls. |
| Reviewers fix what can be fixed, flag what can't, and write a short note on each call | Keep Fix as the default path for reviewers; reasons are chips plus an optional short note, never a blank essay box. |
| QA mixes automated metrics with peer review | Let the machine sort and pre-fill: comparer score, which boxes disagree, suggested resolution. The admin confirms, rather than starts from zero. |
| Strict standards, fast offboarding of weak contributors | Worker actions (probation, cut-off) one keypress away from the dispute, with the consequence spelled out before it fires. |
| Clear communication and prompt pay are what contributors praise | Labelers always see where their work stands and why; the "My work" page and feedback are core, not extras. |

Desk-based expert workforces are not our labelers, so we borrow the structure, not the screens: the labeler side stays phone-first and picture-led.

## Rapid Resolve: the admin's fast queue

Build a full-screen, keyboard-first queue at `/resolve` in `web/admin` that shows **one decision at a time** and gets a trained admin through a dispute in **under 5 seconds** when the answer is obvious. The existing dispute detail page stays for hard cases; Rapid Resolve links to it for any item.

### One card per decision, not per dispute

A disagreement creates two disputes (one per task). Showing them separately doubles the work and invites contradictory answers. The queue groups disputes into **decision cards**:

| Card type | Built from | What the admin sees | Choices (key) |
| --- | --- | --- | --- |
| Disagreement | Both `consensus_disagreement` disputes of one pair | Image with label A and label B, differences highlighted | **A is right** (1), **B is right** (2), **Both fine** (3), **Both wrong** (4) |
| Review reject | `review_rejected` | Label, reviewer's reason chips and note | **Uphold reviewer** (R), **Overturn** (A) |
| Major fix | `review_rejected` with a correction attached | Original vs correction, overlay toggle | **Use correction** (C), **Keep original** (A), **Both wrong** (R) |
| Recheck fail | `recheck_failed` | Label, reviewer's reason, "labeler is on probation/cut-off" banner | **Uphold** (R), **Overturn** (A) |
| Gold fail | `gold_failed` | Label vs gold answer, comparer score | **Fail stands** (R), **Pass them** (A), **Gold answer is wrong** (G) |

Each choice maps to existing resolve calls on each dispute behind the card (for example "A is right" = approve A's task, reject B's). Write that mapping once, in `web/admin/src/lib/rapid/decisions.ts`, with a unit test per row. "Gold answer is wrong" passes the worker and opens a `gold_flagged` item for project setup, because a bad gold answer fails everyone.

Always available: **S** skip (goes to the back of the queue), **D** open the full detail page, **Z** undo the last decision, **?** shortcut sheet.

### The card layout

- **The image fills the screen.** On open, auto-zoom to the area where the labels disagree (the union of the unmatched or low-IoU boxes), with a thin outline of the whole image in a corner minimap. **F** fits the whole image.
- **Show the difference, not two copies.** One image, both labels drawn over it: matched boxes thin and grey, disagreeing boxes thick in A-color and B-color, with a class name tag on each. Hold **Space** to flip between A only and B only. Never rely on color alone: A is solid, B is dashed.
- **Context sits in one strip, collapsed by default:** project, class list with colors, the one instruction paragraph about the disputed classes, comparer score, and a labeler card (status, agreement rate, open disputes, "3rd fail this week"). Labeler identity is shown to admins only, never to reviewers.
- **Choices sit in a fixed bottom bar**, same position on every card, at most four, each with its key printed on it. Reasons are optional chips on **Shift+1..9** (the plain keys belong to the choices); a note is required only on "Both wrong" and "Gold answer is wrong".

### Making it fast

1. **Prefetch** the next 3 cards and their images while the admin looks at the current one, so the next card appears with no spinner.
2. **Optimistic with a 5-second undo.** A choice moves to the next card at once and shows "Resolved · Z to undo" for 5 s. The resolve call is sent when the window closes, with an Idempotency-Key created at the moment of choice and kept for every retry. Undo inside the window sends nothing. Resolves are irreversible on the server, so there is no undo after the window; say so in the toast.
3. **Group similar cards.** Queue order options: Oldest first (default), By labeler (all of one person's disputes back to back, with a "Put this labeler on probation" action at the end of their run), By class pair (for example all "cow vs calf" disagreements together, which also surfaces unclear instructions).
4. **Suggested choice, never auto-applied.** Where the data points one way, pre-highlight a choice with a one-line reason: "Near miss: IoU 0.87 against 0.90" or "Reviewer upheld 96% of the time". Enter accepts the highlighted choice. Track how often suggestions are accepted, and hide the suggestion on audited items (below) so rubber-stamping shows up in the numbers.
5. **Bulk actions with guardrails.** From the queue header, an admin can resolve a filtered group at once: "Uphold all open review rejects for labeler X" or "Reject all open disputes of a cut-off worker". The screen first shows the count and the first 6 thumbnails, requires a note, and requires typing the count to confirm. Hard limit of 200 per bulk action.
6. **Session bar** at the top: done this session, median seconds per card, queue remaining for the current filter, and a thin progress bar. No leaderboards.

### Keeping fast decisions honest

- **Speed check:** if an admin makes 10 decisions in a row in under 1.5 s each, show a one-time nudge ("Quick run. Spot-check the next few?") and log it. Do not block.
- **Admin audit sample:** 5% of Rapid Resolve decisions are copied, blind, into a second admin's queue. Disagreements between admins go to a lead and feed an "admin agreement rate" on the overview page. This is the auditor layer applied to admins.
- **Reviewer grading:** every overturned review reject or overturned major fix counts against the reviewer's upheld rate. Reviewers see their overturned calls in a "Calls changed by an admin" list with the admin's note. Reviewers below 85% upheld over their last 100 calls are flagged on the Workers page.
- **No self-resolution:** a card whose labeler or reviewer is the signed-in admin never appears in that admin's queue, and the server refuses it (403).

### Two admins at once

Admins share the queue, so each card is soft-held for 60 s by whoever has it open (a Redis key, best effort, like the lease cap). Other admins' queues skip held cards. If two admins still collide, the second resolve gets 409 `INVALID_STATE`; show "Already resolved by another admin" and move on, with no error styling.

### Tablet and small screens

Admins work at desks, but the queue must work on a tablet: swipe right = the first choice, swipe left = the last, tap the bar for the others. Below 600 px, show the bottom bar as two rows and hide the context strip behind a tab.

## Backend for Rapid Resolve

The key fact that makes this cheap: **both disputes of a pair, the label, the correction and the review all live in the same bucket**, so every card is read and resolved in one single-shard transaction. Build it as one new service, `PgDecisionService` in `corpus/core/review/decisions.py`, wired in `build_services`.

### New routes (admin only, all in `openapi.yaml` and all fakes)

| Route | Does |
| --- | --- |
| `GET /v1/admin/decisions?order=&project_id=&labeler_id=&kind=&class_pair=&limit=` | Returns up to 20 ready-to-show cards: card ref, card type, presigned image (TTL 15 min), every label involved, the per-box match detail, comparer score, labeler card, reviewer upheld rate, suggestion. Skips cards held by another admin and cards involving the caller. Merges shards like `list_open_disputes`. |
| `POST /v1/admin/decisions/{card_ref}/hold` | Soft-holds the card for 60 s: Redis `SET {prefix}dhold:{card_ref} <admin> NX EX 60`. Best effort; skipped if Redis is down. |
| `POST /v1/admin/decisions/{card_ref}/resolve` | Body: `choice`, `reasons[]`, `note`, `decision_ms`, `mode` (`rapid`, `detail`, `bulk`), `suggestion_shown`, `suggestion_accepted`. Needs `Idempotency-Key`. Resolves **every** dispute behind the card in one transaction, or none. |
| `POST /v1/admin/decisions/bulk` | Body: a filter, `choice`, `note`, `expected_count` (at most 200). The server re-runs the filter and refuses with 409 if the count differs. Resolves bucket by bucket; each item uses the derived key `uuid5(bulk_key, dispute_id)`, so a retried bulk never double-resolves. Returns per-item results. |
| `GET /v1/admin/stats/resolve` | Session and team numbers: median decision time, queue size by kind, suggestion acceptance, admin agreement rate, reviewer upheld rates. |

### Schema (`docs/contracts/schema.sql`, idempotent `ALTER`s)

- `disputes` gains `resolved_by uuid`, `choice text`, `card_ref text`, `decision_ms int`, `mode text`, `suggestion_shown text`, `suggestion_accepted bool`. They are ordinary columns, so `rebalancer/copy.py` picks them up from `pg_attribute`; add them to `stress/seed/gen.py` and the checker anyway.
- `ResolveRequest.resolution` gains `accept_correction` (see the corrections section).
- New partial index `disputes (project_id, kind, created_at) WHERE state = 'open'` for the queue filters.
- Identity gains `reviewer_stats (worker_id, calls, upheld, overturned, updated_at)` and `admin_audits (audit_id, card_ref, first_admin, first_choice, second_admin, second_choice, agreed, created_at, settled_at)`.

### Comparer detail

Add `explain(a, b) -> MatchDetail` to every comparer in `corpus/core/consensus/comparers.py`: matched pairs with their IoU or overlap, unmatched items on each side, and class mismatches. It must reuse the same matching code as `compare()`, so the picture never disagrees with the score. Unit tests: symmetric, consistent with `compare()` on every existing fixture, and correct at the exact thresholds.

### Rules the server enforces

- The resolving admin is never the labeler or the reviewer on any dispute behind the card: 403 `WORKER_NOT_ALLOWED`. Add this as a checker clause (under I4) with a seeded-violation self-test.
- A card's choice must match its type (for example `use_correction` only on a major-fix card): 422 otherwise.
- `DisputeResolved` gains `resolved_by`, `choice`, `card_ref` and `mode`. The ladder consumer updates `reviewer_stats` from it, idempotently through `score_events`.
- The admin audit sample is deterministic: `unit_hash(card_ref + "audit") < 0.05`. The second admin's choice is recorded only; the disputes are already resolved. A disagreement shows on the overview for a lead to look at. Reversing an admin decision is out of scope for this stage.

### Suggestions

Keep the logic in one pure function, `suggest(card) -> (choice, reason) | None`, with unit tests per rule. Start with two rules and nothing clever:

1. Gold fail with a score within 5% of the pass threshold: suggest "Pass them", reason "near miss".
2. Review reject where the reviewer's upheld rate is at least 95% over 50+ calls: suggest "Uphold".

Log every card's features and the admin's final choice, so better rules can be fitted later from real decisions.

## Labeler and reviewer upgrades

Apply the same tactics everywhere: one task on screen, the main action in the same place every time, the next item already loaded, and pictures before words. These are additions to the plan's labeler section, not replacements.

### Design rules for every screen

| Tactic | Rule in Corpus |
| --- | --- |
| Thumb zone | On phones, Submit, Skip and the tool switcher sit in the bottom third. Touch targets at least 48 px. Nothing important in the top corners. |
| Few choices per screen (Hick's law) | At most 4 primary actions visible. Everything else behind "More". |
| Recognition over recall | Class chips always show the color swatch and a small example crop, not just the name. |
| Instant, honest status | Every submit ends in one of three clear states: "Sent", "Saved on your phone, will send", or "Not accepted: why". No silent failures. |
| Color plus shape | Every status and label difference uses an icon or line style as well as color (color-blind users, bright sun). |
| Progressive disclosure | Instructions, history and details are one tap away, collapsed by default after the first task of a project. |
| Plain bilingual copy | Short sentences in EN and ES. Have a native speaker from Mexico and one from Colombia review the Spanish strings before release; record the tone choice (tú or usted) in `docs/decisions.md`. |

### Labeler additions

- **Picture-led instructions.** Projects gain per-class example images: 1 to 3 "this is a calf" and 1 to 3 "this is not" crops per class, uploaded on the project page. The instructions drawer opens on these cards, with the markdown below them.
- **Images sized for phones.** Ingest makes a third rendition, `work/{sha}.webp` at 1280 px on the long side. The labeler loads the 320 px thumbnail blurred first, then the work image, and only fetches the original when the person zooms past 100%. Boxes stay in original-image pixels.
- **Data saver.** A setting (on by default when the browser reports a slow connection) that prefetches the next task only on Wi-Fi.
- **Real skip.** Skip takes an optional reason chip ("can't see", "not sure", "image broken") and never shows the same task again (backend below). Three "image broken" skips on one asset flag it for the admin.
- **Late submit when nobody else took it.** Offline work that comes back after the lease ended should still count if the task is untouched. Backend below.
- **Feedback that teaches.** When the app opens and there is new feedback, show one card first: "2 of your labels were corrected. See why." It opens the before/after view. Trial workers see pass or fail per gold item, but never the gold answer, so answers cannot be shared.
- **Daily summary** in the header: "12 today · 9 approved · 1 corrected", in the worker's own timezone (stored on the worker record, set from the browser on first sign-in).

### Reviewer additions

- **Same one-card flow as Rapid Resolve:** prefetch the next 3, Approve is the default (Enter), Fix opens the editor pre-filled, Reject needs a reason chip.
- **Live minor/major indicator.** While the reviewer edits a fix, a badge shows "Minor fix: labeler still passes" or "Major fix: goes to an admin". It calls a preview route rather than re-implementing the comparer in TypeScript, so the badge and the server can never disagree.
- **Your calls.** A "Calls changed by an admin" list with the admin's note, and the reviewer's own upheld rate.

### Backend for these

| Change | Detail |
| --- | --- |
| `POST /v1/reviews/{task_ref}/preview-fix` | Body: `lease_token`, `corrected_payload`. Returns `{severity: minor\|major, score}` using the project comparer. Read-only, no idempotency key. |
| Skip with exclusion | `POST /v1/tasks/{task_ref}/release` accepts `{"skip": true, "reason": ...}`. It adds the worker to `excluded_workers` in the same transaction and emits `LeaseExpired` as today, plus a `TaskSkipped` event. |
| Late submit | Submit accepts an expired lease when the task is back in `queued`, `lease_version` still equals the presented token, the last lease row belongs to this worker, and the lease ended no more than 30 minutes ago. It re-leases and submits in one transaction, bumping `lease_version`. Any claim by someone else bumps the version first, so fencing still holds. Add race tests against the sweeper and a re-claimer. |
| Class examples | `projects.class_examples` (jsonb of S3 keys per class) plus a presigned upload route on the project page. |
| Work rendition | Ingest writes `work/{sha}.webp` (1280 px, quality 80) next to the thumbnail; `renditions.work` on the asset; the lease sends it as `work_url`. Existing assets fall back to the original. |
| Worker timezone | `workers.timezone` (IANA name), set once from the browser; `labels_today` uses it. |

## Corrections to the existing plan

These close holes in the plan as written. Each needs a `docs/decisions.md` entry. Defaults are given; the owner can overrule them later.

### Review fix and resolution

1. **`accept_correction` resolution.** The plan gives admins only approve or reject on a major fix, so agreeing with the reviewer throws away the good correction. Add `accept_correction`: the task becomes `approved`, the export uses the correction, the labeler gets a `check_fail`, and the work is not paid (reversal if it was). The reviewer counts as upheld.
2. **Single-choice classification has no minor fix.** `classify_exact` scores 1 or 0, so every fix is major. For `classify@1` projects, the reviewer screen offers Approve and Reject only, and Reject asks for the correct class as part of the reason. For `classify@2`, set `tags_jaccard` agreement at 0.8 by default, configurable per project.
3. **Gold answer is wrong.** Approving a `gold_failed` dispute with choice `gold_wrong` must undo the trial failure: if that was the worker's only gold fail, they return to `trial` with the item counted as a pass. The gold asset is marked `gold_flagged` and no longer handed out until an admin fixes or retires it.
4. **Optional tie-break before the admin** (decide before building; default **off**). When a pair disagrees, create one `review` task for a reviewer first; only if the reviewer cannot side with A or B does it become an admin dispute. This could cut admin load sharply, but it delays the labelers' feedback.

### Ladder and worker actions

5. **Admin status changes go through score events.** Invariant I8 replays `score_events` to get each status, so `admin_set_status` must write an `admin_override` fact carrying the admin id and note, and the replay must apply it. Show it in the worker timeline.
6. **Reinstating a `trial_failed` worker** needs fresh gold: `tasks_gold_once` means they can never see the same gold asset twice. Refuse the reinstate (409, with a clear message) if the project has fewer than `trial_size` unseen gold assets for that worker.
7. **Reinstating a `cut_off` worker** does not undo exclusions or reversals already applied. Work that was rejected stays rejected. The confirm dialog says so.

### Local stack (Part 0)

8. **Ports.** Use 16830 (labeler) and 16831 (admin), not 3000 and 3001, per `docs/contracts/coexistence.md`.
9. **Own compose project.** Run local mode as compose project `corpuslocal` with its own volumes, and refuse to start if the stress stack's `cpx-shard-0` is running, with a message saying how to stop it. `make local-reset` only ever uses `docker compose -p corpuslocal down -v`.
10. **Rebalancer off by default.** It needs the Docker socket to start shards. Enable it only with `WITH_REBALANCER=1`, and print a warning that it can start containers.
11. **Lock it to this computer.** Publish every backend port on `127.0.0.1` only, and generate a random `DEMO_SESSION_SECRET` per install into an ignored `.env.local`.
12. **Coordinate with the other agents first.** `web/labeler` had uncommitted edits by other agents (onboarding, sign-in, i18n, `sw.js`). Before any labeler work, check `git status`, and either wait for those to land or agree an order. Never overwrite another agent's uncommitted work.

### Admin data

13. **Exports during bucket moves.** The export job reads bucket by bucket through `router.with_bucket` and `bucket_read`, so a move cannot make it miss or repeat rows. The JSONL format is versioned (`export_version: 1`), documented in `docs/contracts/export.md`, and contains no worker ids.
14. **Vendors.** Add `projects.vendor` (free text for now). The progress page groups by vendor, then project.
15. **Progress counts.** Keep the plan's 30 s cache, but also time the query on the 53M-task seed if it still exists; if it takes over 2 s, read counts from the OpenSearch task index instead.

## Order of work and definition of done

Keep the plan's order and slot the new work in where its dependencies land. Commit each step on `main` with its tests and updated fakes, and re-run the Part 0 local check after every step.

1. Part 0: local stack, with corrections 8 to 12.
2. Schema and config, including `class_examples`, `vendor`, `timezone` and the new `disputes` columns.
3. Classification, with correction 2.
4. Projects and the lease, including the work rendition.
5. Review fix, with `preview-fix`, `accept_correction` and corrections 1 and 3.
6. Dispute detail **and** `PgDecisionService` with `explain()` on the comparers. The admin UI agent starts here, building Rapid Resolve first and the detail page second.
7. Workers, with corrections 5 to 7, `reviewer_stats` and admin audits.
8. Labeler feedback, skip with exclusion and late submit.
9. Progress and export, with corrections 13 to 15.
10. Bulk actions and suggestions, last, because they are the easiest to get wrong and the least needed on day one.

Open decisions to put to the owner, with the defaults used meanwhile: tie-break before admin (off), pay on `accept_correction` (unpaid), Spanish tone (tú), reviewer upheld-rate flag threshold (85%), audit sample rate (5%).

### Tests to add

- **Unit:** the card-choice-to-resolution mapping (every row), `suggest()` rules, `explain()` consistency with `compare()`, minor/major thresholds, the late-submit conditions.
- **Race:** two admins resolving the same card; a bulk action against a single resolve on the same dispute; late submit against the sweeper and a re-claimer; skip against a concurrent claim; `admin_set_status` against a running saga.
- **Property:** extend the Hypothesis state machine with fix, `accept_correction`, card resolution, skip and late submit, so it still predicts every response.
- **Invariants:** admin never resolves own or own-reviewed work (I4); a pair's two disputes are resolved by one card (new clause); `label_corrections` survives a bucket move; I8 replays `admin_override`.
- **Playwright, demo mode and local stack:** a Rapid Resolve run of 20 mixed cards by keyboard only, including one undo and one collision with a second browser; a reviewer fix that flips from minor to major; a labeler skip that never returns; an offline submit that lands late.
- **Short stress pass** on the local stack with `SHARDS=4`: the claim rate is within 10% of before, `GET /v1/admin/decisions` has p95 under 300 ms with 10,000 open disputes seeded, and the FINDING-304/305 live check (kill one shard under load; pods stay ready and clients get 503 with `Retry-After`).

### Done means

- [ ] Full pytest suite green (603 plus new), checker clean after every race, property and stress run.
- [ ] On the local stack, moving to the next Rapid Resolve card takes under 150 ms with prefetch, measured in Playwright.
- [ ] Every new route is in `openapi.yaml`, `fakes.py` and both web fake APIs, and `test_ui_api_fakes.py` passes.
- [ ] Screenshots at 400 px and desktop in `docs/screenshots/` for Rapid Resolve, the reviewer fix, the labeler feedback card and the project page.
- [ ] Every ruling recorded in `docs/decisions.md`; `SYSTEM_OVERVIEW.md` updated for the new routes, tables and events.
- [ ] Both Vercel demos redeployed and smoke-checked with `test`, `reviewer` and `admin`, with Rapid Resolve working on the fake data.

---

# Appendix: the approved UI-stage plan (merged with earlier instructions)

## Step 1: run it locally (Part 0, with corrections 8 to 12)
- **Commands:** `make local`, `make local-sim`, `make local-stop`, `make local-reset`, wrapping `scripts/local.sh`. The only requirement is Docker Desktop.
- **The stack:**
  - It runs as compose project **`corpuslocal`** with its own volumes. It refuses to start if the stress stack's `cpx-shard-0` is running, and says how to stop it.
  - **Backend containers**, all from `deploy/api.Dockerfile`: the API, relay, ladder, sweeper and ingest worker. The rebalancer only runs with `WITH_REBALANCER=1`, with a warning, because it needs the Docker socket.
  - **Data services:** identity, 1 shard (`SHARDS=4` optional), Redis, Redpanda and LocalStack. OpenSearch only with `WITH_OPENSEARCH=1`.
  - **The two websites** are built with `CORPUS_API_URL` set: labeler on **16830**, admin on **16831**.
  - Every port is bound to `127.0.0.1`. CPU limits keep it all well under 8 cores.
  - A random `DEMO_SESSION_SECRET` is written to an ignored `.env.local`.
- **Seed** (runs after `corpus bootstrap`, `corpus/cli.py:219`):
  - a box project and a classification project, with classes, instructions and example images;
  - the sample farm photos, sent through the real LocalStack and ingest path;
  - gold answers;
  - accounts `test`, `reviewer` and `admin` (passwords match the names);
  - some labels already made, so the review and dispute queues aren't empty.
- **Local sign-in:** the same login screens. In local mode the `/api` route proxies to the real API and adds `X-Worker-Id` (and `X-Admin`) from the session cookie. It's still not real authentication; that comes with AWS.
- **`make local-sim`:** the stress test's simulated labelers at a gentle, adjustable rate, so the dashboards show live activity.
- **README** ("Run Corpus on your computer") in both the repo and the public README: requirements, commands, links, accounts and troubleshooting.

## Steps 2 to 10: the UI stage (amendment order)
2. **Schema and config.**
   - Project fields: classes, instructions, `multi_label`, rates, status, `config_version`, `class_examples`, `vendor`.
   - `workers.timezone`.
   - The new `disputes` columns, `label_corrections`, `reviewer_stats` and `admin_audits`.
   - Everything as idempotent `ALTER`s in `docs/contracts/schema.sql`. New tables are registered in `rebalancer/copy.py`, `stress/seed/gen.py` and `tests/invariants/check.py`.
3. **Classification.**
   - `classify@2` (multi-tag) and `tags_jaccard`, with agreement at 0.8 per project.
   - Single-choice `classify@1` offers reviewers approve and reject only (correction 2).
   - `validate_for_project()` runs on submit, on fixes and on gold.
4. **Projects and the lease.**
   - Project create, edit and gold upload, plus class-example uploads.
   - `Lease.project` carries classes, instructions and examples.
   - The ingest worker makes a 1280 px `work/{sha}.webp` version of each image, and the lease sends its `work_url`.
   - Media links last at least as long as the lease.
5. **Review fix.**
   - `ReviewDecision` is approve, reject or fix. A minor fix follows the approve path; a major fix opens a dispute.
   - `POST /v1/reviews/{ref}/preview-fix` powers the live minor/major badge.
   - New `accept_correction` resolution (correction 1).
   - "Gold answer is wrong" undoes a trial failure (correction 3). The tie-break step from correction 4 stays **off**.
6. **Disputes and Rapid Resolve backend.**
   - `GET /v1/admin/disputes/{ref}` and the resolved-disputes list.
   - `PgDecisionService` (`corpus/core/review/decisions.py`) with the decisions list, hold, resolve, bulk and `stats/resolve` routes.
   - `explain()` on every comparer, sharing the same matching code as `compare()`.
   - An admin can never resolve their own work or work they reviewed: 403, plus an I4 checker clause.
   - **The admin UI agent starts here:** Rapid Resolve at `/resolve` first, then the detail page.
7. **Workers.**
   - List, detail and history.
   - `admin_set_status`, which writes an `admin_override` score event that the I8 replay applies (corrections 5 to 7).
   - `reviewer_stats` (upheld rate, with a flag below 85%) and admin audits (a 5% blind second-admin sample).
8. **Labeler feedback.**
   - `/me` gains `trial_size` and a daily summary in the worker's timezone.
   - A feedback list and a before/after view.
   - Skip with a reason, after which the task is never shown to that person again. Three "image broken" skips flag the asset.
   - Late submit within 30 minutes if nobody else took the task.
   - **The labeler UI agent works on steps 3 to 8** as their routes land: zoom and pan, a picture-first instructions drawer, the classification tool, the reviewer's one-card flow with Fix and the live badge, "My work", the feedback card, data saver and the thumb-zone layout.
9. **Progress and export.**
   - Grouped by vendor, then project.
   - Export: a JSONL file, versioned and listing no worker ids, read bucket by bucket, documented in `docs/contracts/export.md`.
   - Time the progress query on the 53M-task seed. If it takes over 2 s, use OpenSearch instead.
10. **Bulk actions and suggestions:**
    - bulk resolve with a typed count to confirm, at most 200 items;
    - `suggest()` with its two rules, logged so it can be checked later.

Each step:
- lands on `main` with its contracts (`openapi.yaml`, `events.json`), `fakes.py`, both web fake APIs, tests and a `docs/decisions.md` entry;
- re-runs the local check after it lands.

Ground rules that still apply:
- All agents are Sonnet.
- Docker is capped at 8 cores.
- Follow `coexistence.md`, and stay clear of the other agent on this machine.

**Defaults used until you decide** (recorded as rulings):
- tie-break before an admin: off
- `accept_correction`: unpaid
- Spanish tone: tú
- reviewer flag threshold: 85%
- admin audit sample: 5%
- reviewer pay: none for now

## Kept from earlier instructions and the earlier plan (not dropped by the amendment)
**Standing rules from you:**
- All agents are Sonnet (changed from Opus on 2026-12-02).
- Docker is capped at 8 cores.
- Avoid the other agent on this machine.
- SSD writes stay within the 10 TB cap; time is the priority.
- You make credential and permission grants yourself. A denied action is never routed through an agent.
- The public repo export keeps its privacy scrub: no personal paths, no private documents, no outside company names.
- **Vercel is only for clicking around**, on the built-in fake data. The real backend runs on each person's own computer, on the same simulated stand-ins as the stress test. AWS comes later.

**Answers you gave on this stage:**
- **Labeling:** polish the box tool, and add classification. Polygons and video are out of scope this stage.
- **Reviewing:** reviewers can approve, reject or fix a label.
- **Admin:** all four areas: dispute view, worker management, project setup, and progress with export.
- **Backend:** real endpoints alongside the UI, not demo-only.

**UI details from the earlier plan, still in scope:**
- **Labeler:**
  - Pinch-zoom and pan, double-tap to fit, box handles at a fixed size on screen.
  - Classes and colors come from the lease, and the hard-coded `NEXT_PUBLIC_BBOX_CLASSES` is removed.
  - The instructions drawer opens automatically on the first task of a project.
  - A styled confirm sheet replaces `window.confirm`.
  - Classification: large tag chips, keys 1–9.
  - A "My work" page at `/work`, with before/after views.
  - Skeleton loaders, and every leftover English-only string translated.
- **Reviewer:** Fix opens the same editor, pre-filled with the label. The reason chips stay. The project's instructions are visible.
- **Admin:**
  - Dispute list with Open and Resolved tabs, real counts per kind, filters carried over from the overview tiles, paging, auto-refresh every 30 s.
  - Dispute detail with an overlay toggle and J/K keys for next and previous.
  - Worker list with status and country filters plus search. Worker detail with a timeline, check history, recheck progress and recent labels.
  - Status actions, each with a confirm dialog that spells out what will happen and a required note.
  - Project class editor: EN/ES names, colors, reordering, no removal once a class is in use. Instructions editor with a preview. Gold upload with per-file errors.
  - Progress page: totals, approval and agreement rates, labels per day, the classes people disagree on most.
  - Export: shows the job's status, then a download link.
  - The signed-in admin replaces the free-text admin-id field. Sign-in is translated. Tables switch to cards below 600 px.
- **Small backend fixes:** media links last as long as the lease. `label_under_review` is always an object.
- **Not built, flagged as product decisions:** reviewer pay. An admin can reinstate a `trial_failed` worker, but only with fresh gold (correction 6). A reviewer's own work is spot-checked at the normal rate.

## Verification (amendment's "Done means")
- **Backend:** the full pytest suite (603 tests plus the new ones).
  - Unit tests: card mapping, `suggest()`, `explain()` against `compare()`, the minor/major threshold, and late submit.
  - Race tests: two admins on one card, bulk against single, late submit against the sweeper and a re-claimer, skip against claim, and status actions against a saga.
  - The Hypothesis state machine gains the new actions.
  - Invariant clauses (I4, the pair resolved as one card, corrections surviving a move, I8 `admin_override`), each with a seeded-violation self-test.
- **Frontends:** typecheck, lint and vitest. Playwright in demo mode **and** against the local stack:
  - 20 Rapid Resolve cards by keyboard, with one undo and one collision with a second browser;
  - a reviewer fix that flips from minor to major;
  - a skipped task that never returns;
  - an offline submit that lands late;
  - next card in under 150 ms.
- **Short stress pass on the local stack with `SHARDS=4`:**
  - claim rate within 10% of before;
  - `GET /v1/admin/decisions` p95 under 300 ms with 10k open disputes;
  - the live FINDING-304/305 shard-kill check.
- **Docs and deploy:**
  - Screenshots at 400 px and desktop in `docs/screenshots/`.
  - `SYSTEM_OVERVIEW.md` and `decisions.md` updated.
  - Pushed through the scrubbed export.
  - Both Vercel demos redeployed and smoke-checked with `test`, `reviewer` and `admin`.
