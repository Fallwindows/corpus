/**
 * UI stage screenshots (label screen bbox + classify, instructions drawer) at 400 px and desktop into
 * the repo's docs/screenshots/ui-stage/labeler/. Run with SCREENSHOTS=1 in demo mode.
 */
import { expect, test, type Page } from "@playwright/test";
import { drawBox, PROJECTS, resetApi, signIn, W } from "./helpers";

const OUT = "../../docs/screenshots/ui-stage/labeler";
const SIZES = [
  { name: "400", width: 400, height: 860, mobile: true },
  { name: "1280", width: 1280, height: 860, mobile: false },
];
const EX = {
  cow: { positive: ["/site/photos/op-cattle-group-sm.a39c17c91a.webp", "/site/photos/cattle-overhead-sm.webp"], negative: ["/site/photos/op-rancher-horseback-sm.844fe445da.webp"] },
  calf: { positive: ["/site/photos/op-prairie-herd-sm.cdfc0119a0.webp"], negative: ["/site/photos/pasture-sm.webp"] },
  healthy: { positive: ["/site/photos/op-pasture-walk-sm.5d92e53581.webp"], negative: ["/site/photos/op-vet-stethoscope-sm.367a9407f2.webp"] },
  lame: { positive: ["/site/photos/op-vet-stethoscope-sm.367a9407f2.webp"], negative: [] },
  thin: { positive: ["/site/photos/op-prairie-herd-sm.cdfc0119a0.webp"], negative: [] },
  injured: { positive: ["/site/photos/ranch-work-sm.webp"], negative: [] },
};

async function withExamples(page: Page) {
  await page.route("**/api/v1/tasks/claim", async (route) => {
    const r = await route.fetch();
    if (r.status() !== 200) return route.fulfill({ response: r });
    const j = await r.json();
    j.project.class_examples = EX;
    return route.fulfill({ response: r, json: j });
  });
}

const settle = (page: Page) => page.evaluate(() => { window.getSelection()?.removeAllRanges(); }).then(() => page.waitForTimeout(250));

test.skip(!process.env.SCREENSHOTS || !process.env.DEMO_E2E_USER, "set SCREENSHOTS=1 (demo mode) to capture screenshots");

for (const size of SIZES) {
  test.describe(`ui stage @${size.name}`, () => {
    test.use({ viewport: { width: size.width, height: size.height }, hasTouch: size.mobile, isMobile: size.mobile });
    test.beforeEach(async ({ request }) => { await resetApi(request); });

    test("bbox label screen + instructions drawer", async ({ page }) => {
      await withExamples(page);
      await signIn(page, W.standard, "en", { instructions: "fresh" });
      await page.getByTestId("start-labeling").click();
      await expect(page.getByTestId("instructions")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/instructions-${size.name}.png` });
      await page.getByTestId("instructions-done").click();
      await expect(page.getByTestId("media")).toHaveAttribute("data-status", /ok|placeholder/);
      if (!size.mobile) {
        await drawBox(page, [0.1, 0.35], [0.45, 0.85]);
        await page.keyboard.press("Escape");
        await page.getByTestId("class-calf").click();
        await drawBox(page, [0.55, 0.5], [0.85, 0.8]);
      } else {
        const c = page.getByTestId("bbox-canvas");
        const b = (await c.boundingBox())!;
        const at = (fx: number, fy: number) => ({ clientX: b.x + b.width * fx, clientY: b.y + b.height * fy });
        const f = { pointerId: 3, pointerType: "touch", isPrimary: true, bubbles: true, button: 0 };
        await c.dispatchEvent("pointerdown", { ...f, ...at(0.1, 0.35) });
        await c.dispatchEvent("pointermove", { ...f, ...at(0.3, 0.6) });
        await c.dispatchEvent("pointerup", { ...f, ...at(0.45, 0.85) });
      }
      await settle(page);
      await page.screenshot({ path: `${OUT}/label-bbox-${size.name}.png` });
      await page.getByTestId("zoom-toggle").click();
      await settle(page);
      await page.screenshot({ path: `${OUT}/label-bbox-zoomed-${size.name}.png` });
      await page.getByTestId("zoom-toggle").click();
      await page.getByTestId("submit").click();
      await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "sent");
      await settle(page);
      await page.screenshot({ path: `${OUT}/label-sent-${size.name}.png` });
      await page.getByTestId("submit").click();
      await expect(page.getByTestId("confirm-sheet")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/confirm-empty-${size.name}.png` });
    });

    test("classify label screen + instructions + review", async ({ page, context }) => {
      await withExamples(page);
      await signIn(page, W.standard, "es", { project: PROJECTS.tags, instructions: "fresh" });
      await page.getByTestId("start-labeling").click();
      await expect(page.getByTestId("instructions")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/instructions-classify-es-${size.name}.png` });
      await page.getByTestId("instructions-done").click();
      await page.getByTestId("lang-toggle").click();
      await page.getByTestId("tag-lame").click();
      await page.getByTestId("tag-thin").click();
      await settle(page);
      await page.screenshot({ path: `${OUT}/label-classify-${size.name}.png` });
      await page.unrouteAll({ behavior: "ignoreErrors" }); // route.fetch would bypass the offline switch
      await context.setOffline(true);
      await page.getByTestId("submit").click();
      await expect(page.getByTestId("submit-result")).toHaveAttribute("data-state", "saved");
      await settle(page);
      await page.screenshot({ path: `${OUT}/label-saved-offline-${size.name}.png` });
      await context.setOffline(false);

      await signIn(page, W.reviewer, "en", { project: PROJECTS.tags });
      await page.getByTestId("start-reviewing").click();
      await expect(page.getByTestId("tag-view")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/review-classify-${size.name}.png` });
    });

    test("loading skeleton", async ({ page }) => {
      await signIn(page, W.standard);
      await page.route("**/api/v1/tasks/claim", async (route) => { await new Promise((r) => setTimeout(r, 3000)); await route.continue().catch(() => undefined); });
      await page.getByTestId("start-labeling").click();
      await expect(page.getByTestId("loading")).toBeVisible();
      await page.screenshot({ path: `${OUT}/loading-skeleton-${size.name}.png` });
      await page.unrouteAll({ behavior: "ignoreErrors" });
    });
  });
}
