import { expect, test } from "@playwright/test";

// Run with: SHOTS=1 E2E_DEMO=1 npx playwright test e2e/ui-pass.spec.ts
// Writes 400px and 1280px screenshots of every screen into docs/screenshots/ui-pass/.
const OUT = "docs/screenshots/ui-pass";
const WORKER = "00000000-0000-0000-0000-0000a11ce007"; // cut_off
const DISPUTE = "d00000000000000000000000000000000d15";

test.skip(!process.env.SHOTS, "screenshots only on demand");

const pages: [string, string][] = [
  ["overview", "/"],
  ["disputes", "/disputes"],
  ["dispute-detail", `/disputes/${DISPUTE}`],
  ["workers", "/workers"],
  ["worker-detail", `/workers/${WORKER}`],
  ["routing", "/routing"],
];

for (const w of [400, 1280]) {
  test(`screens at ${w}px`, async ({ page, browser }) => {
    await page.setViewportSize({ width: w, height: 900 });
    for (const [name, url] of pages) {
      await page.goto(url);
      await page.waitForLoadState("networkidle");
      await page.waitForTimeout(400);
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(overflow, `${name} scrolls sideways at ${w}px`).toBeLessThanOrEqual(0);
      await page.screenshot({ path: `${OUT}/${name}-${w}.png`, fullPage: true });
    }
    // dispute confirm step
    await page.goto(`/disputes/${DISPUTE}`);
    await page.getByRole("button", { name: "Reject work" }).click();
    await page.screenshot({ path: `${OUT}/dispute-confirm-${w}.png`, fullPage: true });
    // signed-out sign-in page
    const ctx = await browser.newContext({ viewport: { width: w, height: 700 }, storageState: { cookies: [], origins: [] } });
    const p2 = await ctx.newPage();
    await p2.goto("/signin");
    await p2.screenshot({ path: `${OUT}/signin-${w}.png`, fullPage: true });
    await ctx.close();
  });
}
