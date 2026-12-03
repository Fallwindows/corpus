import { defineConfig } from "@playwright/test";
import { createHash } from "crypto";

// Two modes:
//  - default: Python fake API (in-memory) on 16814 + Next production build (built WITH CORPUS_API_URL set) on 16812.
//  - E2E_DEMO=1: no backend; Next production build (built WITHOUT CORPUS_API_URL) on 16822 serves the demo API itself.
// Everything is bound to 127.0.0.1.
const demo = process.env.E2E_DEMO === "1";

/** Demo-mode e2e: pre-sign the demo session cookie (same scheme as lib/demo/session.ts) so tests start signed in. */
function demoStorageState(user: string | undefined, baseURL: string) {
  if (!user) return undefined;
  const secret = process.env.DEMO_SESSION_SECRET || "corpus-demo-not-a-secret";
  const sig = createHash("sha256").update(`${secret}:${user}`).digest("base64url");
  const host = new URL(baseURL).hostname;
  return {
    cookies: [{ name: "corpus_admin_session", value: `${user}.${sig}`, domain: host, path: "/", expires: -1, httpOnly: true, secure: false, sameSite: "Lax" as const }],
    origins: [],
  };
}


export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  workers: 1,
  use: {
    baseURL: demo ? "http://127.0.0.1:16822" : "http://127.0.0.1:16812",
    channel: "chrome",
    storageState: demo ? demoStorageState("admin", "http://127.0.0.1:16822") : undefined,
  },
  webServer: demo
    ? [
        {
          command: "npx next start -H 127.0.0.1 -p 16822",
          url: "http://127.0.0.1:16822/api/healthz",
          reuseExistingServer: false,
          cwd: __dirname,
        },
      ]
    : [
        {
          command: "<repo>/.venv/bin/python dev/fake_api.py --port 16814",
          url: "http://127.0.0.1:16814/healthz",
          reuseExistingServer: false,
          cwd: __dirname,
        },
        {
          // CORPUS_API_URL must also have been set when the app was built (rewrites are baked in at build time).
          command: "CORPUS_API_URL=http://127.0.0.1:16814 nice -n 5 npx next start -H 127.0.0.1 -p 16812",
          url: "http://127.0.0.1:16812",
          reuseExistingServer: false,
          cwd: __dirname,
        },
      ],
});
