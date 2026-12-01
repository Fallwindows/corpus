/**
 * Captures every main screen at 375 px (phone) and 1280 px (desktop) into docs/screenshots/ui-pass/.
 * Run with SCREENSHOTS=1 (skipped otherwise so the normal e2e run stays fast).
 */
import { expect, test, type Page } from "@playwright/test";
import { centerCanvas, drawBox, FAKE_API, resetApi, signIn, W } from "./helpers";

const OUT = "docs/screenshots/ui-pass";
const SIZES = [
  { name: "375", width: 375, height: 812 },
  { name: "1280", width: 1280, height: 860 },
];

/** Full-page shot from the top, with no stray text selection (sticky bars otherwise land mid-page). */
async function shot(page: Page, path: string, fullPage = true) {
  await page.evaluate(() => { window.getSelection()?.removeAllRanges(); window.scrollTo(0, 0); });
  await page.waitForTimeout(100);
  await page.screenshot({ path, fullPage });
}

test.skip(!process.env.SCREENSHOTS, "set SCREENSHOTS=1 to capture screenshots");

for (const size of SIZES) {
  test.describe(`screens @${size.name}`, () => {
    test.use({ viewport: { width: size.width, height: size.height } });

    test.beforeEach(async ({ request }) => { await resetApi(request); });

    test("signin + home states", async ({ page }) => {
      await page.goto("/signin");
      await page.evaluate(() => localStorage.setItem("corpus.lang", "en"));
      await page.reload();
      await page.screenshot({ path: `${OUT}/signin-${size.name}.png`, fullPage: true });
      // focus + invalid input states
      await page.getByTestId("worker-input").fill("not-a-uuid");
      await page.getByTestId("worker-input").blur();
      await page.getByTestId("demo-username").or(page.getByTestId("worker-input")).first().focus();
      await page.getByTestId("worker-input").scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${OUT}/signin-fields-${size.name}.png` });
      await page.getByTestId("worker-input").fill("");
      if (process.env.DEMO_E2E_USER) {
        await page.getByTestId("demo-signin").click();
        await expect(page.locator(".banner-error[role=alert]")).toBeVisible();
        await page.screenshot({ path: `${OUT}/signin-error-${size.name}.png` });
      }

      for (const st of ["trial", "standard", "reviewer", "probation", "flagged", "cut_off", "trial_failed"] as const) {
        await signIn(page, W[st]);
        await expect(page.getByTestId("status-card")).toBeVisible();
        await page.screenshot({ path: `${OUT}/home-${st}-${size.name}.png`, fullPage: true });
      }
      await signIn(page, W.trial, "es");
      await expect(page.getByTestId("status-card")).toBeVisible();
      await page.screenshot({ path: `${OUT}/home-trial-es-${size.name}.png`, fullPage: true });

      // home: status request fails (offline / weak signal)
      await signIn(page, W.standard);
      await page.route("**/api/**", (r) => r.abort("internetdisconnected"));
      await page.reload();
      await expect(page.locator(".banner-error[role=alert]")).toBeVisible();
      await page.screenshot({ path: `${OUT}/home-offline-${size.name}.png`, fullPage: true });
      await page.unroute("**/api/**");
    });

    test("onboarding", async ({ page }) => {
      for (const lang of ["en", "es"] as const) {
        await signIn(page, W.standard, lang);
        await page.getByTestId("onboarding-start").click();
        await page.waitForURL("**/onboarding");
        for (let n = 1; n <= 6; n++) {
          await expect(page.getByTestId("onboarding")).toHaveAttribute("data-step", String(n));
          if (n === 2) {
            await page.waitForTimeout(300);
            await centerCanvas(page);
            const c = (await page.getByTestId("practice-canvas").boundingBox())!;
            await page.mouse.move(c.x + c.width * 0.09, c.y + c.height * 0.14);
            await page.mouse.down();
            await page.mouse.move(c.x + c.width * 0.4, c.y + c.height * 0.72, { steps: 6 });
            await page.mouse.up();
            await page.getByTestId("practice-class-calf").click();
            await centerCanvas(page);
            const c2 = (await page.getByTestId("practice-canvas").boundingBox())!;
            await page.mouse.move(c2.x + c2.width * 0.36, c2.y + c2.height * 0.26);
            await page.mouse.down();
            await page.mouse.move(c2.x + c2.width * 0.54, c2.y + c2.height * 0.74, { steps: 6 });
            await page.mouse.up();
          }
          if (lang === "en" || n === 1 || n === 3) {
            const name = `${OUT}/onboarding-${n}${lang === "es" ? "-es" : ""}-${size.name}`;
            // Phone: what fits on screen, plus the bottom of the step (full-page shots misplace the sticky Back/Next bar).
            await shot(page, `${name}.png`, size.width > 400);
            if (size.width <= 400) {
              await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
              await page.waitForTimeout(100);
              await page.screenshot({ path: `${name}-scrolled.png` });
            }
          }
          if (n < 6) await page.getByTestId("onboarding-next").click();
        }
        await page.getByTestId("onboarding-finish").click();
        await expect(page.getByTestId("onboarding-completed")).toBeVisible();
        await expect(page.getByTestId("status-card")).toBeVisible();
        if (lang === "en") await page.screenshot({ path: `${OUT}/home-onboarded-${size.name}.png`, fullPage: true });
      }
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
      await shot(page, `${OUT}/review-reject-reason-${size.name}.png`, size.width > 400);
    });
  });
}
