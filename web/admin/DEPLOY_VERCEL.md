# Deploying the admin dashboard to Vercel (demo mode)

With no environment variables the app runs in **demo mode**: `/api/*` is answered by an in-memory TypeScript
port of `dev/fake_api.py` (`src/app/api/[...path]/route.ts` + `src/lib/demo/fakeApi.ts`) and a banner reads
"Demo data — not connected to a real backend". No backend is needed. Intended for visual/testing demos only.

Caveat: demo state (e.g. resolved disputes) lives in each serverless instance's memory, so it can reset on cold
start, redeploy, or differ between instances. Do not rely on it persisting.

## Option A: Vercel dashboard
1. Vercel -> Add New -> Project -> Import Git repository `Fallwindows/corpus`.
2. Set **Root Directory** to `web/admin`. Framework preset: Next.js (auto-detected).
3. Add **no** environment variables. Deploy.

## Option B: CLI (from `web/admin`)
```
cd web/admin
npx vercel          # preview deployment; accept the defaults, link/create the project
npx vercel --prod   # production deployment
```

## Later: real backend on AWS
Set `CORPUS_API_URL` (no trailing slash, e.g. `https://api.example.com`) in the Vercel project's environment
variables and **redeploy**. The rewrite `/api/:path*` -> `CORPUS_API_URL/:path*` is baked in at build time, so
the variable must be present at build, and a redeploy is required after changing it. The demo banner disappears and
the demo handler returns 404 whenever `CORPUS_API_URL` is set.

## Local reference
- Demo mode: `env -u CORPUS_API_URL npx next build && npx next start -H 127.0.0.1 -p 16822`
  (e2e: `E2E_DEMO=1 npx playwright test`, or `npm run e2e:demo`).
- Python-fake mode: build with `CORPUS_API_URL=http://127.0.0.1:16814 npx next build`, then `npx playwright test`.
- Demo-only dev routes (same as the Python fake): `POST /api/__dev/reset`, `POST /api/__dev/fail_next {"n": 2}`.
