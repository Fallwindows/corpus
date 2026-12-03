/**
 * UI stage phase 2 screenshots (reviewer fix with the live badge, reject chips, My work, feedback card and
 * before/after, skip chips, your calls) at 400 px and desktop into docs/screenshots/ui-stage/labeler/.
 * Run with SCREENSHOTS=1 in demo mode.
 */
import { expect, test, type Page } from "@playwright/test";
import { resetApi, signIn, W } from "./helpers";

const OUT = "../../docs/screenshots/ui-stage/labeler";
const SIZES = [
  { name: "400", width: 400, height: 860, mobile: true },
  { name: "1280", width: 1280, height: 860, mobile: false },
];
const settle = (page: Page) => page.evaluate(() => { window.getSelection()?.removeAllRanges(); }).then(() => page.waitForTimeout(350));

test.skip(!process.env.SCREENSHOTS || !process.env.DEMO_E2E_USER, "set SCREENSHOTS=1 (demo mode) to capture screenshots");

for (const size of SIZES) {
  test.describe(`phase 2 @${size.name}`, () => {
    test.use({ viewport: { width: size.width, height: size.height }, hasTouch: size.mobile, isMobile: size.mobile });
    test.beforeEach(async ({ request }) => { await resetApi(request); });

    test("reviewer: card, fix with the badge, reject chips", async ({ page }) => {
      await signIn(page, W.reviewer);
      await page.getByTestId("start-reviewing").click();
      await expect(page.getByTestId("box")).toHaveCount(2);
      await expect(page.getByTestId("media")).toHaveAttribute("data-status", /ok|placeholder/);
      await settle(page);
      await page.screenshot({ path: `${OUT}/review-card-${size.name}.png` });
      await page.getByTestId("fix").click();
      const c = page.getByTestId("bbox-canvas");
      const b = (await c.boundingBox())!;
      // select the first box, then nudge (minor) and screenshot, then delete (major) and screenshot
      if (size.mobile) {
        const at = (fx: number, fy: number) => ({ clientX: b.x + b.width * fx, clientY: b.y + b.height * fy });
        const f = { pointerId: 5, pointerType: "touch", isPrimary: true, bubbles: true, button: 0 };
        await c.dispatchEvent("pointerdown", { ...f, ...at(230 / 800, 170 / 600) });
        await c.dispatchEvent("pointerup", { ...f, ...at(230 / 800, 170 / 600) });
      } else {
        await page.mouse.click(b.x + b.width * (230 / 800), b.y + b.height * (170 / 600));
      }
      await page.keyboard.press("ArrowRight");
      await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "minor");
      await settle(page);
      await page.screenshot({ path: `${OUT}/review-fix-minor-${size.name}.png` });
      await page.keyboard.press("Delete");
      await expect(page.getByTestId("fix-badge")).toHaveAttribute("data-badge", "major");
      await settle(page);
      await page.screenshot({ path: `${OUT}/review-fix-major-${size.name}.png` });
      await page.getByTestId("fix-back").click();
      await page.getByTestId("reject").click();
      await page.getByTestId("chip-wrong_class").click();
      await settle(page);
      await page.screenshot({ path: `${OUT}/review-reject-chips-${size.name}.png` });
    });

    test("skip chips", async ({ page }) => {
      await signIn(page, W.standard);
      await page.getByTestId("start-labeling").click();
      await expect(page.getByTestId("media")).toHaveAttribute("data-status", /ok|placeholder/);
      await page.getByTestId("skip").click();
      await expect(page.getByTestId("skip-sheet")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/skip-chips-${size.name}.png` });
    });

    test("home with the feedback card, the before/after, My work, and your calls", async ({ page }) => {
      await signIn(page, W.standard);
      await expect(page.getByTestId("feedback-card")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/feedback-card-${size.name}.png` });
      await page.getByTestId("feedback-see").click();
      await expect(page.getByTestId("bbox-diff")).toBeVisible();
      await expect(page.getByTestId("media")).toHaveAttribute("data-status", /ok|placeholder/);
      await settle(page);
      await page.screenshot({ path: `${OUT}/before-after-boxes-${size.name}.png`, fullPage: !size.mobile });
      await page.getByTestId("feedback-next").click();
      await expect(page.getByTestId("tag-diff")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/before-after-tags-${size.name}.png`, fullPage: !size.mobile });
      await page.goto("/work");
      await expect(page.getByTestId("work-list")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/my-work-${size.name}.png`, fullPage: !size.mobile });

      await signIn(page, W.trial);
      await page.goto("/work");
      await expect(page.getByTestId("work-row").first()).toBeVisible();
      await page.getByTestId("work-row").first().click();
      await expect(page.getByTestId("gold-result")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/my-work-trial-${size.name}.png`, fullPage: !size.mobile });

      await signIn(page, W.reviewer);
      await page.goto("/calls");
      await expect(page.getByTestId("calls-list")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/your-calls-${size.name}.png`, fullPage: !size.mobile });
    });

    test("settings sheet and Spanish review card", async ({ page }) => {
      await signIn(page, W.reviewer, "es");
      await page.getByTestId("nav-settings").click();
      await expect(page.getByTestId("settings-sheet")).toBeVisible();
      await settle(page);
      await page.screenshot({ path: `${OUT}/settings-es-${size.name}.png` });
      await page.keyboard.press("Escape");
      await page.getByTestId("start-reviewing").click();
      await expect(page.getByTestId("box")).toHaveCount(2);
      await page.getByTestId("fix").click();
      await settle(page);
      await page.screenshot({ path: `${OUT}/review-fix-es-${size.name}.png` });
    });
  });
}
