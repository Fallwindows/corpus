import { test } from "@playwright/test";

// Run with: SHOTS=1 npx playwright test e2e/screenshots.spec.ts
// Python fake in proxy mode; in demo mode (E2E_DEMO=1) the dev routes live on the app itself under /api.
const FAKE = process.env.E2E_DEMO === "1" ? "http://127.0.0.1:16822/api" : "http://127.0.0.1:16814";
const OUT = "docs/screenshots";
const SIZES = [
  { w: 1440, h: 900 },
  { w: 1024, h: 768 },
];
const WORKER = "00000000-0000-0000-0000-0000a11ce007"; // cut_off
const DISPUTE = "d00000000000000000000000000000000d15";

test.skip(!process.env.SHOTS, "screenshots only on demand");

test("screenshots", async ({ page, request }) => {
  await request.post(`${FAKE}/__dev/reset`);
  const pages: [string, string][] = [
    ["overview", "/"],
    ["disputes", "/disputes"],
    ["dispute-detail", `/disputes/${DISPUTE}`],
    ["workers", "/workers"],
    ["worker-detail", `/workers/${WORKER}`],
    ["routing", "/routing"],
  ];
  for (const { w, h } of SIZES) {
    await page.setViewportSize({ width: w, height: h });
    for (const [name, url] of pages) {
      await page.goto(url);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(400);
      await page.screenshot({ path: `${OUT}/${name}-${w}.png`, fullPage: true });
    }
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/disputes");
  await page.getByRole("button", { name: "ES", exact: true }).click();
  await page.waitForTimeout(300);
  await page.screenshot({ path: `${OUT}/disputes-es-1440.png`, fullPage: true });
});
