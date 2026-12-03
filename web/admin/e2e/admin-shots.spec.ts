import { expect, test, type Page } from "@playwright/test";

// Run with: SHOTS=1 E2E_DEMO=1 npx playwright test e2e/admin-shots.spec.ts
// Writes 400px and desktop screenshots of Projects (list, edit) and Workers (list, detail, a confirm dialog).
const OUT = "../../docs/screenshots/ui-stage/admin";
const FAKE = "http://127.0.0.1:16822/api";
const PNG = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==", "base64");

test.skip(!process.env.SHOTS, "screenshots only on demand");
test.beforeEach(async ({ request }) => { await request.post(`${FAKE}/__dev/reset`); });

async function settle(page: Page, w: number) {
  await page.waitForTimeout(350);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow, `scrolls sideways at ${w}px`).toBeLessThanOrEqual(0);
}

for (const [label, w, h] of [["desktop", 1440, 900], ["400", 400, 820]] as const) {
  test(`projects at ${label}`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: h });
    await page.goto("/projects");
    await expect(page.getByTestId("project-row").first()).toBeVisible();
    await settle(page, w);
    await page.screenshot({ path: `${OUT}/projects-list-${label}.png`, fullPage: true });

    await page.getByRole("link", { name: "Herd health tags" }).click();
    await expect(page.getByTestId("class-list")).toBeVisible();
    await page.getByTestId("pj-instructions").fill("# Herd tags\n\nTag **every** condition you can see.\n\n- Pick at least one tag\n- Zoom in on the legs");
    await page.getByTestId("ex-file-lame-positive").setInputFiles({ name: "lame.png", mimeType: "image/png", buffer: PNG });
    await expect(page.getByTestId("ex-item-lame-positive")).toHaveCount(1);
    await page.getByTestId("class-remove-0").click();
    await page.getByTestId("pj-save").click();
    await expect(page.getByTestId("project-banner")).toContainText("cannot be removed");
    await settle(page, w);
    await page.screenshot({ path: `${OUT}/projects-edit-${label}.png`, fullPage: true });
  });

  test(`workers at ${label}`, async ({ page }) => {
    await page.setViewportSize({ width: w, height: h });
    await page.goto("/workers");
    await expect(page.getByRole("table", { name: "Workers" }).locator("tbody tr").first()).toBeVisible();
    await settle(page, w);
    await page.screenshot({ path: `${OUT}/workers-list-${label}.png`, fullPage: true });

    await page.getByTestId("worker-search").fill("Pedro G.");
    await page.getByRole("link", { name: "Pedro G." }).click();
    await expect(page.getByTestId("timeline")).toBeVisible();
    await settle(page, w);
    await page.screenshot({ path: `${OUT}/workers-detail-${label}.png`, fullPage: true });

    await page.getByTestId("act-cut_off").click();
    await page.getByTestId("action-note").fill("Second serious fail this week");
    await page.waitForTimeout(250);
    await page.screenshot({ path: `${OUT}/workers-confirm-${label}.png` });
  });
}
