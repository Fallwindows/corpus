import { defineConfig } from "@playwright/test";
import { existsSync } from "fs";
import { homedir } from "os";
import { join } from "path";

/**
 * E2E against `next start` (LABELER_URL, default 127.0.0.1:16811). Proxy mode: dev fake API on 127.0.0.1:16810 (dev/run-e2e.sh).
 * Demo mode: dev/run-e2e-demo.sh (LABELER_URL=:16821, FAKE_API_URL=<url>/api, no Python server).
 * (coexistence.md: only these ports.) Servers must already be running — see
 * handoff/web-labeler.md. We do not download browsers: PW_CHROMIUM overrides the binary; otherwise a
 * cached Playwright Chromium headless shell is used if present, else the installed Google Chrome.
 */
const cached = join(homedir(), "Library/Caches/ms-playwright/chromium_headless_shell-1234/chrome-headless-shell-mac-arm64/chrome-headless-shell");
const executablePath = process.env.PW_CHROMIUM || (existsSync(cached) ? cached : undefined);

export default defineConfig({
  testDir: "tests/e2e",
  timeout: 60_000,
  workers: 1,
  retries: 0,
  reporter: [["list"]],
  use: {
    baseURL: process.env.LABELER_URL || "http://127.0.0.1:16811",
    launchOptions: executablePath ? { executablePath } : undefined,
    channel: executablePath ? undefined : "chrome",
    trace: "off",
    screenshot: "off",
    video: "off",
  },
});
