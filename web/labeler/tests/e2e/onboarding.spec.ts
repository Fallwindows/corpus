import { expect, test, type Page } from "@playwright/test";
import { centerCanvas, signIn, W } from "./helpers";

const STEPS = 6;

/** Fails the test if the onboarding flow calls the API (the practice box must stay local). */
function watchApi(page: Page) {
  const calls: string[] = [];
  page.on("request", (r) => { if (new URL(r.url()).pathname.startsWith("/api/")) calls.push(r.url()); });
  return calls;
}

async function expectStep(page: Page, n: number) {
  await expect(page.getByTestId("onboarding")).toHaveAttribute("data-step", String(n));
  const dots = page.getByTestId("onboarding-dots").locator("li");
  await expect(dots).toHaveCount(STEPS);
  await expect(dots.nth(n - 1)).toHaveAttribute("aria-current", "step");
}

test("home offers onboarding; the flow can be completed and home then shows it as completed", async ({ page }) => {
  await signIn(page, W.standard);
  const start = page.getByTestId("onboarding-start");
  await expect(start).toBeVisible();
  await expect(start).toHaveText("Go through onboarding");
  await expect(page.getByTestId("onboarding-completed")).toHaveCount(0);

  await start.click();
  await page.waitForURL("**/onboarding");
  const api = watchApi(page);

  await expectStep(page, 1);
  await expect(page.getByText("Step 1 of 6")).toBeVisible();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Welcome to Corpus");
  await expect(page.getByTestId("onboarding-back")).toHaveCount(0);
  await page.getByTestId("onboarding-next").click();

  // Step 2: the practice box is local only.
  await expectStep(page, 2);
  await expect(page.getByRole("heading", { level: 1 })).toBeFocused();
  await page.getByTestId("practice-class-calf").click();
  await centerCanvas(page);
  const c = page.getByTestId("practice-canvas");
  const b = (await c.boundingBox())!;
  await page.mouse.move(b.x + b.width * 0.35, b.y + b.height * 0.3);
  await page.mouse.down();
  await page.mouse.move(b.x + b.width * 0.45, b.y + b.height * 0.5, { steps: 4 });
  await page.mouse.move(b.x + b.width * 0.55, b.y + b.height * 0.75, { steps: 4 });
  await page.mouse.up();
  await expect(page.getByTestId("practice-box")).toHaveCount(1);
  await expect(page.getByTestId("practice-status")).toContainText("Boxes drawn: 1");

  // Back and Next both work.
  await page.getByTestId("onboarding-next").click();
  await expectStep(page, 3);
  await expect(page.getByText("A 100-task trial")).toBeVisible();
  await page.getByTestId("onboarding-back").click();
  await expectStep(page, 2);
  for (let n = 2; n < STEPS; n++) {
    await page.getByTestId("onboarding-next").click();
    await expectStep(page, n + 1);
  }
  await expect(page.getByTestId("onboarding-next")).toHaveCount(0);
  expect(api).toEqual([]); // the whole flow, practice box included, never touched the API
  await page.getByTestId("onboarding-finish").click();

  await page.waitForURL("**/home");
  await expect(page.getByTestId("onboarding-completed")).toHaveText("Onboarding completed ✓");
  await expect(page.getByTestId("onboarding-start")).toBeVisible(); // can redo it

  await page.reload();
  await expect(page.getByTestId("onboarding-completed")).toBeVisible();
});

test("onboarding in Spanish", async ({ page }) => {
  await signIn(page, W.trial, "es");
  await expect(page.getByTestId("onboarding-start")).toHaveText("Hacer la introducción");
  await page.getByTestId("onboarding-start").click();
  await page.waitForURL("**/onboarding");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("Bienvenido a Corpus");
  await expect(page.getByText("Paso 1 de 6")).toBeVisible();
  for (let n = 1; n < STEPS; n++) await page.getByTestId("onboarding-next").click();
  await expect(page.getByTestId("onboarding-finish")).toHaveText("Empezar a etiquetar");
  await page.getByTestId("onboarding-finish").click();
  await page.waitForURL("**/home");
  await expect(page.getByTestId("onboarding-completed")).toHaveText("Introducción completada ✓");
});

test.describe("phone (375 px)", () => {
  test.use({ viewport: { width: 375, height: 812 }, hasTouch: true, isMobile: true });

  test("every onboarding step fits the screen with 44 px controls", async ({ page }) => {
    await signIn(page, W.standard);
    await page.getByTestId("onboarding-start").click();
    await page.waitForURL("**/onboarding");
    for (let n = 1; n <= STEPS; n++) {
      await expectStep(page, n);
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
      const primary = page.getByTestId(n === STEPS ? "onboarding-finish" : "onboarding-next");
      expect((await primary.boundingBox())!.height).toBeGreaterThanOrEqual(44);
      if (n === 2) {
        await centerCanvas(page);
        const c = (await page.getByTestId("practice-canvas").boundingBox())!;
        await page.touchscreen.tap(c.x + c.width / 2, c.y + c.height / 2); // a tap is not a box
        await expect(page.getByTestId("practice-box")).toHaveCount(0);
      }
      if (n < STEPS) await primary.click();
    }
    await page.getByTestId("onboarding-finish").click();
    await page.waitForURL("**/home");
    await expect(page.getByTestId("onboarding-completed")).toBeVisible();
  });
});
