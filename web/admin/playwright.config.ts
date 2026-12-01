import { defineConfig } from "@playwright/test";

// Fake API (in-memory) on 16814, Next (production build) on 16812. Both bound to 127.0.0.1.
export default defineConfig({
  testDir: "e2e",
  timeout: 30_000,
  workers: 1,
  use: { baseURL: "http://127.0.0.1:16812", channel: "chrome" },
  webServer: [
    {
      command: "<repo>/.venv/bin/python dev/fake_api.py --port 16814",
      url: "http://127.0.0.1:16814/healthz",
      reuseExistingServer: false,
      cwd: __dirname,
    },
    {
      command: "CORPUS_API_URL=http://127.0.0.1:16814 nice -n 5 npx next start -H 127.0.0.1 -p 16812",
      url: "http://127.0.0.1:16812",
      reuseExistingServer: false,
      cwd: __dirname,
    },
  ],
});
