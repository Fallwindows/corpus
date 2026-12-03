# Decisions: local mode (UI stage step 1, Part 0)

Rulings made while building `make local`. To be merged into `docs/decisions.md`.

**L1. Separate compose file, own project.** Local mode is `deploy/local/compose.yaml`, compose project
`corpuslocal`, label `com.corpuslocal=1`, its own named volumes, no `cpx-` names. The test/stress stack
(`deploy/compose.yaml`, `corpusplat`) is untouched. `make local-reset` runs only
`docker compose -p corpuslocal ... down -v`. `scripts/local.sh` refuses to start while `cpx-shard-0` runs.

**L2. Ports.** Published on 127.0.0.1 only: labeler 16830, admin 16831, LocalStack 16832, API 16833
(recorded in `coexistence.md`). Databases, Redis and Redpanda are not published at all, so local mode
cannot collide with the test stack. LocalStack is published because the browser loads presigned media
URLs; the API container gets `CORPUS_AWS_ENDPOINT=http://127.0.0.1:16832` (it only presigns, never calls
S3), every other container uses `http://localstack:4566`. The API port is published for curl and `/docs`.

**L3. A third web build mode, chosen by an explicit flag.** `CORPUS_API_URL` set *and*
`CORPUS_LOCAL_MODE=1` (set only by `web/*/Dockerfile`) = local mode: no rewrite; `app/api/[...path]`
proxies to the API and sets `X-Worker-Id` from the signed sign-in cookie (admin app: plus `X-Admin: 1`).
The client's `X-Worker-Id` and `X-Admin` are dropped. `CORPUS_API_URL` alone keeps the old rewrite
(the labeler's `dev/run-e2e.sh` and the admin Playwright run rely on it); unset keeps demo mode (Vercel)
byte-for-byte the same. Local builds are `output: "standalone"`; demo/proxy builds are unchanged.

**L4. Local mode keeps `NEXT_PUBLIC_DEMO_MODE=1`.** That flag drives the sign-in screens, the logout
links and both middlewares, which live in files outside this step. Consequence: the "Demo data" banner
also shows in local mode, which is wrong there. Follow-up for the UI owner: show a "Local" banner when
`NEXT_PUBLIC_LOCAL_MODE=1` (labeler `components/Chrome.tsx` `DemoBanner`, admin `src/app/layout.tsx`).

**L5. Admin worker lookup.** The admin app reads another worker's status with `GET /v1/workers/me` and
that worker's id in `X-Worker-Id` (`lib/api.ts` `api.worker`). The admin proxy forwards a client
`X-Worker-Id` for exactly that call (GET, valid UUID); every other admin call uses the admin's own id.

**L6. Fixed ids shared by seed and websites.** `test` = `22222222-2222-4222-8222-222222222222`
(standard), `reviewer` = `33333333-3333-4333-8333-333333333333` (reviewer), `admin` =
`00000000-0000-4000-8000-0000000000ad` (the admin app's `DEFAULT_ADMIN_ID`). These match the demo fakes,
so `reviewer / reviewer` works in demo mode too. Box project = `...0001` (the labeler's default
project), classification project = `...0002`, simulation project = `...0003`.

**L7. Seed.** `corpus/localseed`, run in a one-shot container. Bootstrap calls `corpus.cli.bootstrap`
with in-network shard DSNs (the CLI's `--shards` hardcodes `127.0.0.1:1654x`). Projects use demo rates
(double label 25 %, review 50 %, `trial_size` 3 = the 3 gold photos) so the queues fill from a few labels.
The 18 full-size sample photos are uploaded per project to the vendor-drop bucket and go through the real
ingest worker. Pre-made labels go through the real API by three seed-only workers: Ana labels (box
project until 3 labels wait for review and 1 for a second label, at most 8; classification project until
2 wait for a second label, at most 10), Ben gives every second label a different answer (consensus
disputes), Rita rejects one box review (a review_rejected dispute). So `test` and `reviewer` start with
fresh queues. Labels are made once (skipped when Ana already has labels); photos are
re-uploaded on every run because LocalStack community keeps no data across restarts (ingest restores
the media files of a duplicate).

**L8. Simulation.** `make local-sim` runs `stress/locustfile.py` unchanged in the tools container against
its own project (`...0003`) with fresh synthetic images, so bots never drain the farm-photo queues.
Admin bots are off (they would empty the dispute queue); late submits off; 30 % disagreement and 20 %
review rejects keep new disputes coming.

**L9. Rebalancer opt-in.** `WITH_REBALANCER=1` only, with a printed warning: it mounts the Docker socket.
Its provisioner still creates `cpx-shard-N` containers on 16540+N with the `com.corpusplat` label and
bind-mounts the repo's `postgresql.conf` by its in-container path, so in local mode a split would collide
with the test stack's names and fail the mount. Backend follow-up below.

## UI-stage integration (first run of both websites against the real backend)

**L10. Presign endpoint vs call endpoint.** The API container reached LocalStack only to presign, so one
`CORPUS_AWS_ENDPOINT=http://127.0.0.1:16832` (the address a browser uses) was enough. `POST
/v1/admin/projects/{id}/gold-uploads` writes the `.gold.json` sidecar from the API process, and from inside
the container 127.0.0.1:16832 is nothing: the route answered 503 UNAVAILABLE. New setting
`CORPUS_AWS_PUBLIC_ENDPOINT` (empty = same as `CORPUS_AWS_ENDPOINT`): presigned GET/PUT URLs use it, real S3
calls use `CORPUS_AWS_ENDPOINT`. Local compose now gives the API `CORPUS_AWS_PUBLIC_ENDPOINT=http://127.0.0.1:16832`
and the default `http://localstack:4566` like every other container. Production sets neither difference.

**L11. admin2 and the seed.** The admin site has two demo accounts (`admin`, `admin2`); local mode now
enrolls both worker ids (`ADMIN2_ID` = `...0bb`) so two admins can collide on a card (hold, second resolve
409, audit). Seed additions: a multi-tag project (classify@2, `...0004`, originals only, no gold); a mirrored
and a cropped copy of every non-gold photo for the box and classification projects (ffmpeg in the tools
image; a different hash so ingest makes tasks), giving 33 box tasks to label instead of 15; real class example
photos uploaded through the real class-examples route; `Seed labeler Gus` (3 labels approved at once, then
probation by an admin: the recheck saga queues them, Rita fails one: a recheck_fail card); Tom now starts in
trial and fails one gold photo, so the LADDER makes him trial_failed with a real gold history (a worker
created directly as trial_failed has none, and Reinstate then wants a `project_id` the Workers page does not
send); Fay is the one left in trial. The feedback decisions are made by the `reviewer` account itself, so its
"Calls changed by an admin" list is not empty.

**L12. Status actions.** `probation` allows only `cut_off`; a probation worker is not reinstated directly
(409 INVALID_STATE). The smoke check does cut_off then reinstate on a worker it creates, and checks that
reinstating the seeded trial_failed worker is refused with 409 NOT_ENOUGH_GOLD (3 gold photos exist, Tom saw one).

**L14. Cookie names.** Cookies are per host, not per port, so both sites on `127.0.0.1` shared the cookie name
`corpus_demo_session`: signing in to the admin site replaced the labeler's session (then 401 on every labeler
call). The admin site's cookie is now `corpus_admin_session` (web/admin lib/demo/session.ts, its e2e config).

**L15. Seed order.** The feedback for `test` (three labels, approve / minor fix / reject by the `reviewer`
account, the reject overturned by an admin) is made FIRST, while the box review queue holds only those three
labels. Made after the other pre-made labels it silently did nothing (the oldest review in the queue is
never one of ours and a released lease comes straight back), so `test` had no feedback and `reviewer` no
changed calls. It now raises when it cannot finish, and the smoke check asserts both before it adds its own.
A priority second-label task can be served before a plain label: the smoke check holds it and takes the plain one.

**L13. UI smoke.** `scripts/local_smoke_ui.py` (python3 standard library, run by `make local-smoke`)
makes its own labels, reviews and disputes (so the seeded queues are barely touched) and approves seeded
reviews that come first in the queue. It uses about eight box tasks and leaves rates and lease length as it found them.

## Backend follow-ups (not done here: outside this step's files)

1. `corpus bootstrap` needs a `--shard-dsn` (or env) option; `--shards N` hardcodes host ports.
2. `corpus.common.migrate` reads `docs/contracts/schema.sql` relative to the source tree, and
   `deploy/api.Dockerfile` does not copy `docs/contracts`: bootstrap cannot run from the API image alone
   (the local tools image adds the file).
3. `deploy/api.Dockerfile` has no ffmpeg, so it cannot run the ingest worker (the local tools image adds it).
4. `LocalDockerProvisioner` needs configurable container name prefix, label, port base and network
   (see L9) before the rebalancer is useful in local mode.

**L16. Step 9 and 10 on the local stack.** The seed gives the box project the vendor "Vendor North" and the two classification projects "Vendor South" (the simulation project has none), so Progress shows two vendor groups and a "No vendor" group. `make local-reset && make local && make local-smoke` passed (192 UI-stage checks, including progress, an export downloaded from LocalStack with no worker id in the file, bulk dry run). The progress read took 14 ms uncached on the 1-shard stack (tiny data; says nothing about 53M tasks, decisions #82). Screenshots at 400 px and desktop: `docs/screenshots/ui-stage/admin/progress-*.png`, `export-*.png`. The smoke check uses up sample tasks: reset before running it again.
