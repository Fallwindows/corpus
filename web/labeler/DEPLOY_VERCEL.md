# Deploying the labeler to Vercel (demo mode)

With no backend configured the site runs in **demo mode**: `app/api/[...path]/route.ts` serves an in-memory
TypeScript port of `dev/fake_api.py` (`lib/demo/fakeApi.ts`), and a yellow "Demo data — not connected to a
real backend" banner is shown. The dev sign-in screen (seeded workers) is unchanged.

State lives in server memory. Vercel serverless instances can be recycled or run in parallel, so the queue and
worker progress may occasionally reset. That is fine for a visual/testing demo.

## Option A: Vercel dashboard
1. Vercel -> Add New -> Project -> import the Git repo `Fallwindows/corpus`.
2. Set **Root Directory** to `web/labeler` (framework preset: Next.js, detected from `vercel.json`).
3. Leave **Environment Variables empty** (do not set `CORPUS_API_URL`) -> demo mode.
4. Deploy.

## Option B: CLI
Run from `web/labeler`:

```bash
npx vercel          # preview deployment (link/create the project when prompted)
npx vercel --prod   # production deployment
```

Do not set `CORPUS_API_URL` for the demo.

## Later: real backend on AWS
Set `CORPUS_API_URL` (e.g. `https://api.example.com`, no trailing path) in the Vercel project's environment
variables and **redeploy**. The value is read at build time: `next.config.ts` then adds the `/api/:path*`
rewrite to that URL, drops the demo banner, and the demo route handler 404s as a guard.

## Local checks
- `npm run e2e:demo` -> build without `CORPUS_API_URL`, `next start` on port 16821 (override with `DEMO_PORT`), run
  Playwright against it (no Python server).
- `npm run e2e` -> original flow: Python fake on 16810 + proxy mode on 16811.
