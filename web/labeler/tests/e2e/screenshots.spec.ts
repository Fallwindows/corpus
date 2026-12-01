/**
 * Captures every main screen at 375 px (phone) and 1280 px (desktop) into docs/screenshots/.
 * Run with SCREENSHOTS=1 (skipped otherwise so the normal e2e run stays fast).
 */
import { expect, test } from "@playwright/test";
import { drawBox, FAKE_API, resetApi, signIn, W } from "./helpers";

const OUT = "docs/screenshots";
const SIZES = [
  { name: "375", width: 375, height: 812 },
  { name: "1280", width: 1280, height: 860 },
];

test.skip(!process.env.SCREENSHOTS, "set SCREENSHOTS=1 to capture screenshots");

for (const size of SIZES) {
  test.describe(`screens @${size.name}`, () => {
    test.use({ viewport: { width: size.width, height: size.height } });

    test.beforeEach(async ({ request }) => { await resetApi(request); });

    test("signin + home states", async ({ page }) => {
      await page.goto("/signin");
      await page.evaluate(() => localStorage.setItem("corpus.lang", "en"));
      await page.reload();
      await page.screenshot({ path: `${OUT}/signin-${size.name}.png`, fullPage: size.width > 400 });

      for (const st of ["trial", "standard", "reviewer", "probation", "flagged", "cut_off"] as const) {
        await signIn(page, W[st]);
        await expect(page.getByTestId("status-card")).toBeVisible();
        await page.screenshot({ path: `${OUT}/home-${st}-${size.name}.png`, fullPage: size.width > 400 });
      }
      await signIn(page, W.trial, "es");
      await expect(page.getByTestId("status-card")).toBeVisible();
      await page.screenshot({ path: `${OUT}/home-trial-es-${size.name}.png`, fullPage: size.width > 400 });
    });

    test("label task, placeholder, video, empty, error", async ({ page, request }) => {
      await signIn(page, W.standard);
      await page.getByTestId("start-labeling").click();
      await expect(page.getByTestId("bbox-canvas")).toBeVisible();
      await page.waitForTimeout(300);
      await drawBox(page, [0.1, 0.4], [0.45, 0.85]);
      await page.keyboard.press("Escape");
      await page.getByTestId("class-calf").click();
      await drawBox(page, [0.55, 0.5], [0.85, 0.8]);
      await page.screenshot({ path: `${OUT}/label-${size.name}.png`, fullPage: size.width > 400 });
      if (size.width <= 400) {
        await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
        await page.screenshot({ path: `${OUT}/label-scrolled-${size.name}.png` });
        await page.evaluate(() => window.scrollTo(0, 0));
      }

      // skip until a task with missing media (placeholder) and a video show up
      let gotPlaceholder = false, gotVideo = false;
      for (let i = 0; i < 12 && !(gotPlaceholder && gotVideo); i++) {
        await page.getByTestId("skip").click();
        await expect(page.getByTestId("label-task")).toBeVisible();
        await page.waitForTimeout(250);
        if (!gotVideo && await page.getByTestId("video").isVisible()) {
          gotVideo = true;
          await expect(page.getByTestId("media")).toHaveAttribute("data-status", "ok");
          await page.screenshot({ path: `${OUT}/label-video-${size.name}.png`, fullPage: size.width > 400 });
        } else if (!gotPlaceholder && await page.getByAltText(/No preview/).isVisible().catch(() => false)) {
          gotPlaceholder = true;
          await page.screenshot({ path: `${OUT}/label-placeholder-${size.name}.png`, fullPage: size.width > 400 });
        }
      }

      // lease warning: short lease
      await request.post(`${FAKE_API}/dev/lease-ttl?seconds=45`);
      await page.getByTestId("skip").click();
      await expect(page.getByTestId("lease-warning")).toBeVisible();
      await page.screenshot({ path: `${OUT}/label-lease-warning-${size.name}.png`, fullPage: size.width > 400 });
      // lease expired
      await request.post(`${FAKE_API}/dev/lease-ttl?seconds=2`);
      await page.getByTestId("skip").click();
      await expect(page.getByTestId("expired")).toBeVisible({ timeout: 8_000 });
      await page.screenshot({ path: `${OUT}/label-expired-${size.name}.png`, fullPage: size.width > 400 });
      await request.post(`${FAKE_API}/dev/lease-ttl?seconds=600`);

      // media failed to load
      await page.route("**/dev/media/**", (r) => r.abort("internetdisconnected"));
      for (let i = 0; i < 4; i++) {
        await page.getByTestId("skip").click();
        await expect(page.getByTestId("skip")).toBeEnabled();
        await expect(page.getByTestId("media")).not.toHaveAttribute("data-status", "loading");
        if (await page.getByTestId("media-error").isVisible().catch(() => false)) break;
      }
      await expect(page.getByTestId("media-error")).toBeVisible();
      await page.screenshot({ path: `${OUT}/label-media-failed-${size.name}.png`, fullPage: size.width > 400 });
      await page.unroute("**/dev/media/**");

      // empty state: the trial worker's gold pool exists, so use a fresh project id with no tasks
      await page.evaluate(() => localStorage.setItem("corpus.projectId", "00000000-0000-4000-8000-0000000000ff"));
      await page.evaluate(() => localStorage.removeItem("corpus.held.22222222-2222-4222-8222-222222222222.labeler"));
      await page.goto("/label");
      await expect(page.getByTestId("empty")).toBeVisible();
      await page.screenshot({ path: `${OUT}/empty-${size.name}.png`, fullPage: size.width > 400 });
      await page.evaluate(() => localStorage.removeItem("corpus.projectId"));

      // error: cut-off worker trying to claim
      await signIn(page, W.cut_off);
      await page.goto("/label");
      await expect(page.getByTestId("error")).toBeVisible();
      await page.screenshot({ path: `${OUT}/error-not-allowed-${size.name}.png`, fullPage: size.width > 400 });
    });

    test("review task", async ({ page }) => {
      await signIn(page, W.reviewer);
      await page.getByTestId("start-reviewing").click();
      await expect(page.getByTestId("review-task")).toBeVisible();
      await page.waitForTimeout(300);
      await page.screenshot({ path: `${OUT}/review-${size.name}.png`, fullPage: size.width > 400 });
      await page.getByTestId("reject").click();
      await page.screenshot({ path: `${OUT}/review-reject-reason-${size.name}.png`, fullPage: size.width > 400 });
    });
  });
}
