# Handoff: labeler website (`web/labeler/`)

The PWA that labelers and reviewers use. It is built with Next.js 15 (App Router), React 19, TypeScript and plain CSS modules, and has no UI framework. Every page is a client component and is prerendered as a static shell. All API calls go through `/api/*`, which Next proxies to `CORPUS_API_URL`, so the browser never makes a cross-origin call.

## How to run (local, no real stack)
Only ports **16810** (fake API) and **16811** (web) are used, both bound to 127.0.0.1. Nothing points at k3d 16880, the shards on 1654x, or identity on 16530.

```bash
cd web/labeler
npm ci
npm run fake-api            # in-memory API on 127.0.0.1:16810 (needs the repo .venv; CORPUS_PY overrides)
npm run dev                 # http://127.0.0.1:16811 — or: npm run build && npm start
```

To point the app at a real API, set `CORPUS_API_URL=http://127.0.0.1:168xx`. Set it for `next build` as well, because the rewrites are compiled into the build. The default is the fake API on 16810.

Other client environment variables:

| Variable | Default | Effect |
|---|---|---|
| `NEXT_PUBLIC_CORPUS_PROJECT_ID` | dev project `00000000-0000-4000-8000-000000000001` | Project the app claims from |
| `NEXT_PUBLIC_BBOX_CLASSES` | `cow,calf,horse,sheep,goat,dog,person,vehicle,other` | Box classes offered |
| `NEXT_PUBLIC_TRIAL_SIZE` | 100 | Total shown in the trial progress |
| `NEXT_PUBLIC_SHOW_DEV_WORKERS` | on | Set to `0` to hide the seeded-worker buttons |

### Checks

| Command | What it runs |
|---|---|
| `npm run typecheck` | `tsc --noEmit` |
| `npm run lint` | ESLint flat config with `next/core-web-vitals` and `next/typescript` |
| `npm test` | Vitest, 23 unit tests |
| `npm run build` | Production build |
| `npm run e2e` | `dev/run-e2e.sh`, 15 Playwright tests |
| `npm run screenshots` | Re-captures `docs/screenshots/` at 375 px and 1280 px |

`dev/run-e2e.sh` first checks that 16810 and 16811 are free and refuses to start if they are not. It then builds the app, starts the fake API and `next start`, runs Playwright, and on exit kills only the two PIDs it started.

Playwright does not download browsers. It uses the cached `chromium_headless_shell-1234`, or `PW_CHROMIUM=<path>` if set, and falls back to the installed Chrome.

### Fake API (`web/labeler/dev/fake_api.py`)
This wraps `corpus.api.app.create_app(services=…)` around subclasses of `corpus/api/fakes.py`. Nothing under `corpus/` was edited.

What the subclasses add on top of the stock fakes:
- **Claim pools:** pool by status and role as in the real `claim_pool`: trial gets gold, a reviewer with `role=reviewer` gets review or recheck, `cut_off` and `trial_failed` get 403.
- **Project match:** a claim only returns tasks from the requested project.
- **Lease values:** `expires_at` and `lease_token` are stamped at claim time.
- **Enrolment:** unknown worker ids are auto-enrolled as trial.
- **Counters:** submit and decide increment the worker's counters.

Seeded data:
- Seven workers, one per status (UUIDs `1111…` to `7777…`, listed on the sign-in screen).
- 40 label tasks: every third has no media. Plus 4 videos: 2 playable (`/dev/media/sample.webm`, a 23 KB clip made with ffmpeg `testsrc2`) and 2 with no media.
- 40 gold tasks and 20 review/recheck tasks that carry `label_under_review`.
- Media are generated SVGs served at `/dev/media/*.svg`.

Dev-only routes, used by the e2e tests:

| Route | Effect |
|---|---|
| `POST /dev/reset` | Clears and reseeds everything |
| `POST /dev/fail-next?op=submit\|decide\|claim&n=1` | The next n calls return 503 `UNAVAILABLE` with `Retry-After: 1` |
| `POST /dev/lease-ttl?seconds=N` | Lease length for later claims |
| `GET /dev/submissions` | Every received submit or decide, with worker, key, replay flag and payload |

## What's done
- **Screens**
  - **Dev sign-in.** Labelled "DEV ONLY" in a yellow banner. Takes a UUID, can generate one, has an optional project id, and has quick-pick buttons for the seeded workers.
  - **Home.** Reads `/v1/workers/me` and shows each of the seven statuses with a plain-language explanation in EN and ES. Trial shows a progress bar (X/100). Other statuses show checks passed and failed. Reviewers get a "Review labels" button; `cut_off` and `trial_failed` get no work buttons.
  - **Label task.** Claim, then the media with a watermark, the box tool, the class chips, a box list, Skip (release) and Submit.
  - **Review task.** Shows the label under review read-only. The labeler is never shown, because the API does not send it. Approve, or Reject with a required reason; quick-reason chips fill the text.
  - **Other states.** Empty (204), not allowed (403), too many leases (429), network or server errors with retry, lease expired, and lease lost.
- **API behaviour.** The core is `lib/outbox.ts`, which is pure logic. The store is `lib/idbStore.ts` on IndexedDB, with an in-memory fallback.
  - **One key per action.** Every submit, decide and release gets one `Idempotency-Key` per user action. The entry (key plus the exact body string) is persisted *before* the first attempt. Every retry resends the same key and a byte-identical body.
  - **Retryable failures.** A network error, any 5xx, 408 or 429 is retried. A 503 is retried inline up to 3 times within a 12 s budget, honouring `Retry-After` (seconds or HTTP date) as a floor under exponential backoff with jitter. While it waits the button reads "The server is busy. Trying again…".
  - **Offline.** When offline, the entry is queued at once, a toast says it is saved on the device, and the app moves on.
  - **Background sync.** A loop runs `flush()` on the `online` event, on `visibilitychange` and on a timer. It is not gated on `navigator.onLine`. A Web-Locks-free in-flight set stops one tab sending the same entry twice.
  - **Results.** 2xx, including `Idempotent-Replay`, counts as done. A 409 (`LEASE_EXPIRED`, `LEASE_MISMATCH`, `INVALID_STATE`) or a 404 shows "This task is no longer yours…" and claims the next task. A queued entry that later fails for good raises an error toast.
  - **Pending-sync badge.** The top bar shows "N waiting to sync"; tapping it syncs now. An "Offline" pill appears when offline.
  - **Lease countdown.** It is corrected by the server `Date` header when the skew is over 1.5 s. Under 60 s it turns amber with a warning banner. At 0 the task is disabled and offers "Next task".
  - **Resume after reload.** The held lease and the draft are stored in localStorage per worker, role and project, so a reload resumes the task.
- **Task-UI registry** (`tasks/registry.ts`, `tasks/types.ts`). A task UI is `{schemaId, versions, mediaTypes, emptyDraft, toPayload, confirmKey, Editor, Viewer}`. v1 ships `bbox@1`. An unknown schema shows a "not supported, please skip" message. A media type the UI can't label (video for bbox) shows the player plus the note that frame-level labeling is a later task UI.
- **Bbox tool**
  - **Payload.** `{"boxes":[{"x","y","w","h","cls"}]}` in source-image pixels, origin top-left, rounded to 0.1 px and clamped to the image. Client ids are stripped; empty or too-small boxes are dropped. This is the exact `bbox@1` / `bbox_iou` contract.
  - **Drawing layer.** The SVG overlay uses `viewBox = 0 0 W H` with `getScreenCTM()`, so coordinates are scale-independent.
  - **Input.** Pointer Events cover mouse, touch and pen, with `touch-action: none` and pointer capture. A tap is not a box.
  - **Editing.** Drag on empty space to draw. Tap a box to select it, drag it to move, drag a corner to resize. Handles are 22 CSS px and the hit pad is 16 px. A class chip applies to the selected box and to new boxes.
  - **Box list.** Selecting and deleting from the list gives screen-reader and keyboard access. Undo keeps 50 steps.
  - **Desktop shortcuts.** 1–9 pick a class, Del/Backspace delete, arrows nudge (Shift for 10 px), Esc deselects, Ctrl/Cmd+Z undoes, Ctrl/Cmd+Enter submits.
- **Media protection**
  - No context menu or drag-to-save, no iOS long-press callout, `draggable=false`.
  - The image layer takes no pointer events; the video has `controlsList="nodownload"` and `disablePictureInPicture`.
  - `referrerPolicy=no-referrer`.
  - A faint tiled watermark shows the full worker id and the date over all media.
  - The service worker never caches media or `/api`.
- **Missing media vs. failed media.** These are deliberately different.
  - A **null** `media_url`/`thumb_url` (dev, or not yet transcoded) gets a generated placeholder SVG at the asset's dimensions (800×600 if unknown), and the box tool stays usable.
  - A real URL that **fails to load** (weak signal, expired signed URL) shows "The image did not load… Try again, or skip". The box layer is hidden and Submit/Approve/Reject are disabled until a retry succeeds, so nobody labels a blank image (that could end a trial).
  - While media is still loading, submit is disabled too.
- **PWA.** `manifest.webmanifest` (standalone, 192 and 512 PNG plus SVG icons) and a hand-written `public/sw.js`:
  - registered only in production;
  - `/_next/static` is cache-first;
  - navigations are network-first with an offline fallback to the cached shell;
  - after registration the page posts the `/_next/static` chunks it already loaded to the worker, so the shell reopens offline even after the very first visit (covered by an e2e test);
  - `/api` and cross-origin requests are ignored.
- **Security headers.** `X-Frame-Options DENY`, `nosniff`, `Referrer-Policy no-referrer`, and a `Permissions-Policy` that turns off camera, microphone and geolocation.
- **Languages.** English and Spanish. The toggle is in the top bar; the default comes from `navigator.languages` and is remembered. Class names are translated for display, but the payload keeps English ids.
- **Layout and accessibility.**
  - Mobile-first layout, tested at 360, 375 and 1280 px with no horizontal scroll, including the top bar with the Offline and pending-sync badges (below 520 px they collapse to an icon and "↻ N", with the full text kept for screen readers).
  - Toasts appear at the top, under the header, so they never cover the sticky Submit bar.
  - Touch targets are at least 44–56 px. On phones the actions sit in a sticky bottom bar.
  - Visible `:focus-visible` rings, labelled controls, `aria-invalid`, `role=alert` and `role=status`.
  - Respects `prefers-reduced-motion` and dark mode.

## Tests (all passing)
- **Vitest (23 tests)**, in `tests/unit/outbox.test.ts` and `tests/unit/geometry.test.ts`.
  - The entry is persisted before sending.
  - A 503 is retried with the same key and an identical body, and waits at least `Retry-After`.
  - Offline queues the entry at once; a later `flush` resends the same key, and an `online` flush delivers it.
  - 409 is terminal, and a replay counts as success.
  - Entries flush in creation order with failures isolated; nothing is double-sent while in flight; `pending()` filters by worker.
  - IndexedDB keeps entries across a new store instance (a page reload), and the reloaded outbox resends the same key.
  - Bbox geometry and the payload-contract shape; the registry.
- **Playwright (15 tests)**, in `tests/e2e/labeler.spec.ts`.
  1. Sign in, claim, draw a box, submit. Asserts the payload shape, that coordinates are in source pixels, and that the key matches.
  2. **Offline then online.** Submit while offline: the request fails, the badge shows "1 waiting to sync", and the entry with that key is in IndexedDB. Back online, the badge clears. Asserts every attempt carried the **same Idempotency-Key** and identical body, and the server applied it exactly once.
  3. A 503 is retried inline with the same key.
  4. A 409 `LEASE_MISMATCH` shows the message and the next task is claimed.
  5. Trial progress 37/100; the reviewer rejects (a reason is required) and approves, with one key per action.
  6. The Spanish toggle and keyboard shortcuts (class 3, Delete, Ctrl+Z).
  7. 360 px touch input: draw with touch pointer events, a tap is not a box, no horizontal scroll.
  8. PWA: the manifest and icons are served, and the service worker becomes ready with scope `/`.
  9. Lease expiry: with a 3 s lease the warning appears, then the expired banner; Submit disappears and "Next task" claims again.
  10. Media load failure (requests aborted): retry overlay, Submit disabled, no box layer. After un-blocking, Retry loads the image and Submit is enabled.
  11. Playable video (`dev/sample.webm`): the `<video>` has `controlslist=nodownload`, the note is shown, only Skip is offered.
  12. Offline reload after the first visit: the service worker serves the shell and the app shows "No connection" instead of the browser error page.
  13–14. 375 px, EN and ES: with a queued submit offline, the pending and Offline badges fit the top bar without overlapping the language toggle, and there is no horizontal scroll.
  15. A cut-off worker gets no work buttons and sees an error on `/label`.
- **Screenshots.** `web/labeler/docs/screenshots/*-{375,1280}.png` covers sign-in, home for each status (plus Spanish), label (and scrolled at 375), placeholder, playable video, lease warning, lease expired, media failed, empty, not-allowed error, review, review rejection with the reason required, and the offline + pending top bar at 375 in EN and ES. Phone captures are viewport-sized (a full-page capture draws the sticky action bar over the content); desktop captures are full-page.

## Stubbed / not done
- **Auth** is the v0 `X-Worker-Id` header from the dev sign-in screen. There is no real sign-in; the screen is labelled DEV ONLY.
- **Video** shows the player, or a placeholder when the URL is null, plus a note. There is no frame or segment labeling (`segment@1` needs its own task UI in the registry). HLS adaptive streaming is not wired in; a plain `<video src>` is used.
- **Class list** is a client configuration value, `NEXT_PUBLIC_BBOX_CLASSES`. See the API gaps below.
- **Background Sync API**: the queue flushes only while a tab of the app is open (on load, `online`, visibility change and a timer). Replay from the service worker is not implemented.
- **Empty-submit confirmation** uses `window.confirm`. It works in browsers, but a styled in-page dialog would be nicer and easier to test.
- **Pinch-zoom** for small objects on phones is not implemented; the image is fit to the screen.
- **Multi-tab use**: the in-flight guard is per tab. Two tabs flushing at once could send the same entry concurrently. That is harmless because the server dedupes on the key, but Web Locks would remove it.
- **Content-Security-Policy**: none is set yet, because the media host (CloudFront) is not known.

## API gaps found (for the backend / orchestrator)
1. **No way for a worker to learn their project(s).** `ClaimRequest` needs `project_id`, but no endpoint lists a worker's enrolled projects. The UI uses an environment variable or the dev sign-in field.
2. **No task-type configuration on the lease.** The bbox class list (and in future any per-project UI configuration) is not in `Lease` or anywhere else. Suggest adding `task_config` (for example `{"classes": [...]}`) to `Lease` or to a `GET /v1/projects/{id}`.
3. **`trial_size` is not exposed.** `WorkerStatusView` has `trial_passes` but not the target. The UI hard-codes 100 (`NEXT_PUBLIC_TRIAL_SIZE`).
4. **Skip returns the same task.** Release puts the task back in `queued` without excluding the worker, so the next claim is likely to hand back the same task (highest priority, oldest). A labeler cannot skip past an asset they can't label (for example a video under bbox). Suggest `release` with `{"skip": true}` adding the worker to `excluded_workers`, or a cooldown.
5. **No self-enrolment route.** `GET /v1/workers/me` returns 404 for an unknown worker. The fake auto-enrols; the real API needs onboarding, because `/v1/admin/workers` is admin-only.
6. **`label_under_review` type.** The engine fills it from `fetchval(payload)` on jsonb. If the asyncpg jsonb codec is not registered, that is a JSON *string*, which would fail `dict[str, Any]` validation. The UI tolerates both forms; worth confirming on the Postgres path.
7. **Clock skew.** `Lease.expires_at` is absolute server time. The UI corrects for skew using the HTTP `Date` header (1 s resolution). A `lease_seconds_remaining` field would be cleaner.
8. **Signed URLs expire before the lease does.** `PRESIGN_EXPIRY_S = 300` while `lease_seconds = 600`. Resuming a task after a reload more than 5 minutes into the lease, or retrying a failed image late, always hits an expired URL. The UI now blocks labeling and offers Retry or Skip, but Retry cannot help with an expired signature. Suggest presign TTL ≥ lease TTL, or an endpoint to re-sign a held lease's media.
9. **Offline submits are bounded by the lease.** A submit queued offline for longer than the remaining lease comes back `LEASE_EXPIRED` when it finally syncs, and the work is lost: the UI tells the user "A saved answer could not be delivered". A server-side grace period for submits whose Idempotency-Key was minted before expiry, or a lease extension, would avoid losing field work on weak signal.
10. **Fake services cannot claim by role.** The stock `FakeTaskEngine.claim` ignores role, status and project, and stamps `expires_at` at seed time, so its leases are expired 10 minutes after the server starts. This is fixed in the launcher's subclasses, not in `corpus/`.
