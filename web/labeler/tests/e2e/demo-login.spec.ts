import { expect, test } from "@playwright/test";

// Demo-mode only (dev/run-e2e-demo.sh sets DEMO_E2E_USER): the test / test account.
test.describe("demo sign-in", () => {
  test.skip(!process.env.DEMO_E2E_USER, "demo mode only");
  test.use({ storageState: { cookies: [], origins: [] } });

  test("signed-out visitors are sent to sign-in and the API refuses them", async ({ page, request }) => {
    await page.goto("/home");
    await expect(page).toHaveURL(/\/signin/);
    const r = await request.get("/api/workers/me", { headers: { "X-Worker-Id": "22222222-2222-4222-8222-222222222222" } });
    expect(r.status()).toBe(401);
  });

  test("wrong password shows an error; test / test signs in", async ({ page }) => {
    await page.goto("/signin");
    await page.getByTestId("demo-username").fill("test");
    await page.getByTestId("demo-password").fill("nope");
    await page.getByTestId("demo-signin").click();
    await expect(page.getByRole("alert")).toBeVisible();
    await page.getByTestId("demo-password").fill("test");
    await page.getByTestId("demo-signin").click();
    await expect(page).toHaveURL(/\/home/);
  });
});
