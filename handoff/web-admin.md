# web/admin — Corpus admin dashboard

Next.js 15 (App Router) + TypeScript, client-rendered, desktop-first (usable at 1024 px). EN/ES toggle
(persisted in localStorage). Only endpoints in `docs/contracts/openapi.yaml` are used; nothing in `corpus/` was touched.

## Run
```
cd web/admin && npm ci
CORPUS_API_URL=http://127.0.0.1:16800 npm run build      # NOTE: rewrites are baked at BUILD time
CORPUS_API_URL=http://127.0.0.1:16800 npm start          # 127.0.0.1:16812
npm run dev                                              # dev server, same port (set CORPUS_API_URL too)
```
`/api/*` is proxied by `next.config.mjs` to `CORPUS_API_URL` (default `http://127.0.0.1:16800`).
Auth v0: the top-bar field holds the admin worker id (sent as `X-Worker-Id`; every call also sends `X-Admin: 1`).

Fake API for dev/tests (in-memory `create_app` + `corpus/api/fakes.py`, never the real stack):
`<repo>/.venv/bin/python web/admin/dev/fake_api.py --port 16814`
(seeds 14 disputes of all four kinds, 8 workers across all statuses, 4 shards + 1 migration; dev-only
`POST /__dev/reset` and `POST /__dev/fail_next {"n":2}` to inject 503s on resolve).

## Tests
- `npm run typecheck`, `npm run lint`, `npm run build`: pass.
- `npm test` (vitest, 12 tests): resolve/idempotency logic (one key per action reused across 503/network retries,
  Retry-After honoured, 409 INVALID_STATE / IDEMPOTENCY_CONFLICT not retried, give-up then same-key retry), sorting, age.
- `npm run e2e` (Playwright, system Chrome, starts fake API on 16814 + built Next on 16812; build with
  `CORPUS_API_URL=http://127.0.0.1:16814` first): queue → open → approve → dispute leaves queue; 503,503,200 with a single
  Idempotency-Key; workers highlight/filter/keyboard sort; routing + Spanish. 4/4 pass.
- Screenshots: `SHOTS=1 npx playwright test e2e/screenshots.spec.ts` → `web/admin/docs/screenshots/*-1440.png|*-1024.png`.

## Behaviour notes
- Resolve: key = `crypto.randomUUID()` created once when the admin confirms; kept in a ref so automatic retries (up to 4
  attempts, Retry-After or exponential backoff, 503 and network errors) and the manual "Try again (same request)" re-send the
  identical key and body. 409 `INVALID_STATE` => "already resolved" message + queue reload; 409 `IDEMPOTENCY_CONFLICT` shown, not retried.
- Dispute list is fetched once with `limit=1000` (API max) and filtered/counted client-side (oldest first). If 1000 rows come
  back the UI says counts may be higher. The list is an eventually consistent read model (stated in the UI).
- Tables: sortable via header buttons (Tab, Enter/Space, `aria-sort`), scroll regions focusable, skip link, `aria-pressed` filters.

## Not available in API v0 (shown in the UI as "Not available in API v0")
1. **List workers** — no endpoint. The Workers page/overview show workers seen as `labeler_id` on open disputes plus ids an admin adds
   by hand (kept in localStorage); each is read with `GET /v1/workers/me` using that worker's id in `X-Worker-Id`
   (works today because `/v1/workers/me` trusts the header). Workers with no open dispute are invisible until added.
   Needs: `GET /v1/admin/workers?status=&limit=&cursor=`.
2. **Worker detail extras** — display name, country, status history, labels submitted, recheck/saga progress.
3. **Dispute detail content** — `DisputeView` has only ids: no asset URL/preview, no label payloads (so no side-by-side compare),
   no reviewer/other labeler, no reason, no project. Needs: `GET /v1/admin/disputes/{ref}` returning the asset (presigned) and
   the competing labels / review decision. The layout already has the two side-by-side panels waiting.
4. **Dispute counts per kind / resolved history** — only open disputes can be listed; counts come from the fetched list.
   Needs a counts endpoint and a `state=resolved` filter for an audit view.
5. **Single dispute GET** — detail page finds the dispute in the open list; a just-resolved or >1000th dispute shows "not in open queue".
6. `GET /v1/admin/routing` returns untyped JSON in openapi.yaml; the UI relies on the shape produced by `identity_routing_info`
   (`routing_version`, `shards[{shard_id,state,buckets}]`, `migrations_in_flight[...]`).

## Other
- Data is sensitive: no analytics, no third-party requests, no data stored beyond UI prefs and manually added worker ids.
- Ports used: 16812 (Next), 16814 (fake API). Real stack untouched.
