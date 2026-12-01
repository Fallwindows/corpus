import { defineConfig } from "@playwright/test";
import { existsSync } from "fs";
import { homedir } from "os";
import { join } from "path";
import { createHash } from "crypto";

/**
 * E2E against `next start` (LABELER_URL, default 127.0.0.1:16811). Proxy mode: dev fake API on 127.0.0.1:16810 (dev/run-e2e.sh).
 * Demo mode: dev/run-e2e-demo.sh (LABELER_URL=:16821, FAKE_API_URL=<url>/api, no Python server).
 * (coexistence.md: only these ports.) Servers must already be running — see
 * handoff/web-labeler.md. We do not download browsers: PW_CHROMIUM overrides the binary; otherwise a
 * cached Playwright Chromium headless shell is used if present, else the installed Google Chrome.
 */
const cached = join(homedir(), "Library/Caches/ms-playwright/chromium_headless_shell-1234/chrome-headless-shell-mac-arm64/chrome-headless-shell");
const executablePath = process.env.PW_CHROMIUM || (existsSync(cached) ? cached : undefined);


/** Demo-mode e2e: pre-sign the demo session cookie (same scheme as lib/demo/session.ts) so tests start signed in. */
function demoStorageState(user: string | undefined, baseURL: string) {
  if (!user) return undefined;
  const secret = process.env.DEMO_SESSION_SECRET || "corpus-demo-not-a-secret";
  const sig = createHash("sha256").update(`${secret}:${user}`).digest("base64url");
  const host = new URL(baseURL).hostname;
  return {
    cookies: [{ name: "corpus_demo_session", value: `${user}.${sig}`, domain: host, path: "/", expires: -1, httpOnly: true, secure: false, sameSite: "Lax" as const }],
    origins: [],
  };
}

const BASE = process.env.LABELER_URL || "http://127.0.0.1:16811";

export default defineConfig({
  testDir: "tests/e2e",
  timeout: 60_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: BASE,
    storageState: demoStorageState(process.env.DEMO_E2E_USER, BASE),
    launchOptions: executablePath ? { executablePath } : undefined,
    channel: executablePath ? undefined : "chrome",
    trace: "off",
    screenshot: "off",
    video: "off",
  },
});
