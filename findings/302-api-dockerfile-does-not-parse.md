# FINDING-302: `deploy/api.Dockerfile` on main does not build (FINDING-300 fix broke the CMD)

**Severity:** high for deployment (the FINDING-300 fix cannot be deployed from main as merged), no runtime/data impact.
**Component:** `deploy/api.Dockerfile` (commit 791f902 / merge 1986fba), owner: infra fixer.

## Repro
```
cd <repo> && docker build -f deploy/api.Dockerfile -t cpx-api:dev .
# ERROR: failed to build: failed to solve: dockerfile parse error on line 13: unknown instruction: "--timeout-keep-alive",
```
The exec-form `CMD [...]` is split over two lines without a trailing `\`, so line 13 is parsed as a new instruction.

## Expected / fix
Add `\` at the end of line 12 (or keep the JSON array on one line). Breaker workaround (not committed to deploy/):
built `cpx-api:dev` from a scratch copy that differs only by that `\` (diff shown in BREAKER_PROGRESS.md step 3b).
Suggest CI runs `docker build` for `deploy/api.Dockerfile`.
